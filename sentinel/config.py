"""Load and validate sentinel_config.json."""

import contextlib
import ipaddress
import json
import os
import re
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field, fields
from datetime import date, time as dtime
from pathlib import Path

from .auth import ROLES, TUTORING_PERMISSIONS
from .api_permissions import API_SCOPE_ENDPOINTS
from .constants import (CONFIG_PATH, DEFAULT_DIAL_DIRECTION,
                        DIAL_DIRECTION_CODEC, DIAL_DIRECTION_PEXIP,
                        DIAL_DIRECTIONS,
                        PEXIP_LAYOUT_FALLBACK)
from .timeutil import DEFAULT_TIMEZONE, get_zone, hhmm_to_minutes, now_utc

PEXIP_LAYOUT_VALUES = frozenset(v for v, _ in PEXIP_LAYOUT_FALLBACK)


class ConfigError(Exception):
    pass


def require_web_config(web, action="start"):
    """Require authentication for the web runtime, not offline config tools."""
    missing = [f"web.{key}" for key in ("secret_key", "users")
               if not getattr(web, key, None)]
    if not (getattr(web, "api_token", None) or any(
            t.enabled for t in getattr(web, "api_tokens", ()))):
        missing.append("web.api_token")
    if missing:
        raise ConfigError(
            f"Refusing to {action}: missing " + ", ".join(missing)
            + " in sentinel_config.json. Run tools/hash_password.py to hash "
            "user passwords and see UPGRADE_WITH_CONFIG_CHANGE.txt."
        )
    tokens = ([web.api_token] if web.api_token else []) + [
        t.token for t in web.api_tokens]
    if any(len(token) < 32 for token in tokens):
        raise ConfigError(f"Refusing to {action}: ordinary API tokens must be at least 32 characters. "
                          "Before deploying 2.16.0, rotate the live token and verify every affected client.")
    if web.deploy_token and web.deploy_token in tokens:
        raise ConfigError("Ordinary API credentials must be different from web.deploy_token.")
    provided = [web.secret_key, *tokens, web.deploy_token,
                *(getattr(user, "password_hash", "") for user in web.users)]
    if any(str(value).upper().startswith("CHANGEME") for value in provided):
        raise ConfigError("Replace the example web credentials before starting or reloading.")
    return web


def _mask(secret):
    return "***" if secret else ""


def _field_names(cls):
    return {f.name for f in fields(cls)}


@dataclass
class DeviceConfig:
    name: str
    school: str
    ip: str
    port: int = 443
    protocol: str = "auto"          # "auto" | "https" | "http"
    username: str = ""
    password: str = ""
    sip_uri: str = ""
    type: str = "codec"             # "codec" | "generic"
    monitor: bool = True
    # Only auto-answering rooms are eligible for the Pexip dial-out fallback.
    auto_answer: bool = False
    # Mute the room's microphones when a call the codec placed connects. The
    # codec's AutoAnswer Mute covers only answered calls.
    mute_on_connect: bool = False


@dataclass
class PexipConfig:
    """Management Node API access. Optional: orchestration works codec-only
    without it."""
    address: str                    # e.g. "https://pexip-mgmt.example.org"
    username: str = ""
    password: str = ""
    verify_tls: bool = True
    # The location dial-outs are placed from. The API refuses a dial with
    # neither a node nor a location.
    system_location: str = ""
    # SIP domain the codecs register under. Pexip matches a dialled alias
    # exactly as alias@<domain>, so VMRs need that form too. Derived from
    # the devices' sip_uri domains when unset.
    sip_domain: str = ""
    # Default layout for a new VMR whose series has none; empty sends no
    # field (Pexip's default). Never applied to an existing VMR.
    default_host_view: str = ""
    # Empty: Pexip reads an unset guest_view as "use the host view".
    default_guest_view: str = ""


@dataclass
class ZoomConfig:
    """Zoom Server-to-Server OAuth credentials: the top-level `zoom` block.
    All empty means no Zoom calls; tutoring sessions read `unknown`."""
    account_id: str = ""
    client_id: str = ""
    client_secret: str = ""

    def configured(self):
        return bool(self.account_id and self.client_id and self.client_secret)


@dataclass
class TutoringConfig:
    """The tutoring monitor: a CSV-imported schedule watched through the
    Zoom API, independent of DL classes. Defaults are documented in
    docs/configuration.md."""
    # Without Zoom credentials the thread only advances time-based states.
    enabled: bool = True
    # Start live polling this many minutes before a session's start.
    lead_minutes: int = 10
    # Seconds between live polls of one meeting; the account-wide "Heavy"
    # rate limit sets a floor, enforced at load.
    poll_interval_sec: int = 90
    # A meeting that starts more than this many minutes after the scheduled
    # start is a late start; no meeting by then reads not_started.
    late_start_grace_min: int = 5
    # Zoom's Report API lags the end of a meeting, often by 30 minutes or
    # more: wait this long after the scheduled end before the first read,
    report_delay_min: int = 15
    # then retry this often,
    report_retry_min: int = 10
    # and give up this long after the scheduled end, finalising with what
    # is known.
    report_cutoff_min: int = 180
    # Variances flag a session and never alert. Ending more than this many
    # minutes early is an early end.
    early_end_grace_min: int = 5
    # Below this percentage of the scheduled length with two or more people
    # in the meeting is limited time together; 0 turns the check off.
    min_together_pct: int = 75


@dataclass
class FarEndConfig:
    """The Zoom far-end check (#373): whether a Zoom-bound room that reads
    connected is actually in the meeting. Needs the `zoom` block; without it
    no call is made. Defaults are documented in docs/configuration.md."""
    enabled: bool = True
    # Seconds between checks of one leg; the account-wide "Heavy" Dashboard
    # rate limit sets a floor, enforced at load.
    poll_interval_sec: int = 120
    # Wait this long after a leg connects before the first check: Zoom's
    # Dashboard lags by up to about a minute.
    first_check_sec: int = 120
    # A far-end warning alerts once it has lasted this long; the board shows
    # it at once. 0: the board only, never an alert.
    alert_after_min: int = 5


CLOSINGS_MODES = ("off", "shadow")


@dataclass
class ClosingsConfig:
    """The school-closings watcher (#535), shadow only: it fetches news
    closings feeds, records what it sees and raises info alerts. It never
    closes a district or cancels a class. A bad block warns and falls back,
    so it can never stop the service starting. Defaults are documented in
    docs/configuration.md."""
    # "off" or "shadow". There is no auto mode; any other value runs as off.
    # A config file without the block runs shadow (see _load_closings); a
    # config built in code, as the tests do, is off, so it never polls.
    mode: str = "off"
    # Seconds between fetches of the news feeds,
    poll_interval_sec: int = 300
    # and between 05:00 and 08:15 local on school days.
    morning_interval_sec: int = 120
    # Seconds between fetches of each district's ParentSquare site.
    parentsquare_interval_sec: int = 900
    request_timeout_sec: int = 10
    # Labels a verdict as before or after the deadline; nothing else.
    decision_deadline: str = "07:45"
    # An N-hour delay is read as "closed until delay_base_time + N hours".
    delay_base_time: str = "08:00"
    # {district: [exact source names]}; replaces the built-in names for the
    # districts it lists.
    names: dict = field(default_factory=dict)
    # Status qualifiers that do not make a notice partial ("No AM BOCES").
    # Empty: every qualifier sends the notice to review.
    harmless_qualifiers: list = field(default_factory=list)


@dataclass
class WebUserConfig:
    username: str
    password_hash: str
    role: str
    enabled: bool = True
    permissions: tuple = ()


@dataclass
class WebAPITokenConfig:
    name: str
    token: str
    scopes: tuple = ()
    enabled: bool = True


@dataclass
class WebConfig:
    secret_key: str = ""
    api_token: str = ""
    users: list = field(default_factory=list)
    # Agent-driven upgrades (#551): the signing key for /api/admin/upgrade/*.
    # Empty turns the deploy endpoints off (404).
    deploy_token: str = ""
    # When set, deploy requests from any other address are refused (403).
    deploy_from: list = field(default_factory=list)
    session_max_age_sec: int = 12 * 60 * 60
    session_idle_sec: int = 2 * 60 * 60
    api_tokens: list = field(default_factory=list)
    diagnostic_targets: list = field(default_factory=list)


@dataclass
class UpgradeConfig:
    """Agent-driven upgrades (#551). The window opens once the day's last
    class has ended and runs to `window_morning_cutoff`; tutoring is not a
    constraint (the operator, 2026-11-30)."""
    window_morning_cutoff: str = "07:00"
    no_class_within_min: int = 30
    health_timeout_sec: int = 180
    # Upgrade backups of this many previous versions are kept; older ones
    # are pruned after each successful upgrade.
    keep_versions: int = 2


@dataclass(frozen=True)
class FallbackRoute:
    caller: str
    callee: str
    path: str = "registrar"
    network_verified: bool = False
    listen_port_verified: bool = False
    verified_at: str = ""
    evidence: str = ""


@dataclass
class FallbackConfig:
    enabled: bool = False
    routes: list = field(default_factory=list)


@dataclass(frozen=True)
class RetiredFeedbackServer:
    """An HttpFeedback server that no longer exists. A slot posting to any
    of `hosts` (lower-cased host names or IPs) is deregistered by the
    HttpFeedback repair, with `reason` in its plan."""
    hosts: tuple = ()
    reason: str = ""


@dataclass
class HttpFeedbackConfig:
    """The HttpFeedback repair's fleet facts (#473). Absent: no server is
    retired, so the repair deregisters nothing for that reason; it still
    removes duplicates and re-registers a stuck last route."""
    retired_servers: tuple = ()

    def retired_hosts(self):
        """{lower-cased host: reason} for plan_for."""
        return {host: server.reason
                for server in self.retired_servers for host in server.hosts}


@dataclass
class ZoomStatusConfig:
    """Zoom's public status feed (#570): an info alert while the room
    connector is not operational. Absent block: off, and nothing is
    fetched. A present block is on unless it says "enabled": false."""
    enabled: bool = False
    # Statuspage v2 summary. status.zoom.us redirects here across origins,
    # which the shared HTTP helper refuses, so the default names it directly.
    url: str = "https://www.zoomstatus.com/api/v2/summary.json"
    # Matched by id first (Zoom reuses names such as "Zoom Rooms"), then by
    # the exact name if the id has gone.
    component_id: str = "3ml2fn8g0psv"
    component_name: str = "Zoom Conference Room Connector"
    poll_interval_sec: int = 300
    request_timeout_sec: int = 15


@dataclass
class FleetPolicyConfig:
    """Fleet policy that used to be hardcoded (#473). Absent: nothing is
    suppressed, no setting is volatile, no ListenPort note is added and
    every `school` is a district. Each is noisier, never destructive."""
    # Codec diagnostic `Type`s that are not actionable for this fleet.
    suppressed_diagnostics: tuple = ()
    # Compiled patterns for codec settings that move by themselves; drift
    # and config history ignore them.
    volatile_settings: tuple = ()
    # Added to a drift alert or config diff that changes SIP ListenPort.
    listenport_warning: str = ""
    # `school` values that are not districts a closure can name.
    closure_excluded_schools: tuple = ()

    def is_volatile(self, path):
        return any(pattern.match(path) for pattern in self.volatile_settings)


# Connection-type keys the code owns: no far end, a Zoom CRC, unclassified,
# and the schedule filter's "Show all" box.
BUILTIN_CONNECTION_KEYS = ("local", "zoom", "other", "all")
_CONNECTION_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class ConnectionType:
    """A partner connection type for the schedule filter (#473): a far end
    whose name matches `name_pattern` (case-insensitive search) or whose
    destination is in one of `domains` (or a subdomain) is this type."""
    key: str
    label: str
    title: str = ""
    name_pattern: "re.Pattern" = None
    domains: tuple = ()


@dataclass
class SentinelConfig:
    poll_interval_sec: int = 60
    school_hours: str = "07:30-15:30"
    # Zone class times are authored in; occurrences are UTC instants
    # expanded through it, so bell times survive DST.
    timezone: str = DEFAULT_TIMEZONE
    # The scheduler's on/off switch; browser authentication does not gate it.
    scheduling_enabled: bool = True
    # "pexip" (Pexip dials the room) or "codec" (room dials the VMR).
    dial_direction: str = DEFAULT_DIAL_DIRECTION
    pexip: PexipConfig = None
    # The calendar grid's default window ("schedule_view" in the file), as
    # local wall clock; the view expands past it when a class falls outside.
    schedule_day_start: str = "07:00"
    schedule_day_end: str = "17:00"
    # Optional full-name -> short-name map for UI column heads and chips.
    display_names: dict = field(default_factory=dict)
    # Always present; an absent block is a monitor with no credentials.
    tutoring: "TutoringConfig" = field(default_factory=TutoringConfig)
    # Always present; an absent block is no credentials.
    zoom: ZoomConfig = field(default_factory=ZoomConfig)
    # Always present; an absent block is the defaults.
    far_end: FarEndConfig = field(default_factory=FarEndConfig)
    # Always present; an absent or bad block is the defaults (shadow).
    closings: ClosingsConfig = field(default_factory=ClosingsConfig)
    # Always present; absent leaves credentials empty so CLI tools can load
    # config while create_app refuses to start the web server without them.
    web: WebConfig = field(default_factory=WebConfig)
    # Always present; an absent block is the defaults.
    upgrade: UpgradeConfig = field(default_factory=UpgradeConfig)
    fallback: FallbackConfig = field(default_factory=FallbackConfig)
    # Always present; an absent block retires no feedback server.
    http_feedback: HttpFeedbackConfig = field(default_factory=HttpFeedbackConfig)
    # Always present; an absent block is off.
    zoom_status: ZoomStatusConfig = field(default_factory=ZoomStatusConfig)
    # Always present; an absent block is the neutral policy.
    fleet_policy: FleetPolicyConfig = field(default_factory=FleetPolicyConfig)
    # Partner connection types, in schedule-filter order. Absent: every
    # class is Local, Zoom or unclassified, as before any partner was named.
    connection_types: tuple = ()
    devices: list = field(default_factory=list)
    raw_path: Path = None
    warnings: list = field(default_factory=list)

    def school_hours_range(self):
        """Return (start_time, end_time) as datetime.time objects;
        load_config has already validated the string."""
        start, end = (dtime(*(int(x) for x in part.split(":")))
                      for part in self.school_hours.split("-"))
        return start, end

    def in_school_hours(self, when=None):
        # In the configured zone, not the host's.
        when = when or now_utc().astimezone(get_zone(self.timezone))
        start, end = self.school_hours_range()
        t = when.time()
        return start <= t <= end

    def effective_dict(self):
        """The running config as --check-config prints it: every field as
        the file spells it, secrets masked, bookkeeping left out."""
        out = {}
        for key, value in asdict(self).items():
            if key in ("raw_path", "warnings", "schedule_day_end"):
                continue
            if key == "schedule_day_start":
                out["schedule_view"] = {"day_start": self.schedule_day_start,
                                        "day_end": self.schedule_day_end}
                continue
            out[key] = value
        if out["pexip"] is not None:
            out["pexip"]["password"] = _mask(self.pexip.password)
        out["zoom"]["client_secret"] = _mask(self.zoom.client_secret)
        out["web"]["secret_key"] = _mask(self.web.secret_key)
        out["web"]["api_token"] = _mask(self.web.api_token)
        out["web"]["deploy_token"] = _mask(self.web.deploy_token)
        for token in out["web"]["api_tokens"]:
            token["token"] = _mask(token["token"])
        for user in out["web"]["users"]:
            user["password_hash"] = _mask(user["password_hash"])
        for row in out["devices"]:
            row["password"] = _mask(row["password"])
        # Compiled patterns, shown as the file spells them: json.dumps
        # cannot print a re.Pattern, so a config with either of these made
        # --check-config crash and every upgrade that validates it fail.
        out["fleet_policy"]["volatile_settings"] = [
            p.pattern for p in self.fleet_policy.volatile_settings]
        for row, kind in zip(out["connection_types"], self.connection_types, strict=True):
            row["name_pattern"] = (kind.name_pattern.pattern
                                   if kind.name_pattern is not None else None)
        return out

    def format_effective(self):
        return json.dumps(self.effective_dict(), indent=2)


# Not derived: the file nests schedule_day_* under "schedule_view", and
# raw_path and warnings are not settings.
KNOWN_TOP_KEYS = {
    "poll_interval_sec", "school_hours", "timezone",
    "scheduling_enabled", "dial_direction", "pexip",
    "schedule_view", "display_names", "tutoring", "zoom", "far_end",
    "closings", "web", "upgrade", "fallback", "http_feedback",
    "fleet_policy", "connection_types", "zoom_status", "devices"
}
KNOWN_PEXIP_KEYS = _field_names(PexipConfig)
KNOWN_SCHEDULE_VIEW_KEYS = {"day_start", "day_end"}
KNOWN_TUTORING_KEYS = _field_names(TutoringConfig)
KNOWN_ZOOM_KEYS = _field_names(ZoomConfig)
KNOWN_FAR_END_KEYS = _field_names(FarEndConfig)
KNOWN_CLOSINGS_KEYS = _field_names(ClosingsConfig)
KNOWN_WEB_KEYS = _field_names(WebConfig)
KNOWN_WEB_USER_KEYS = _field_names(WebUserConfig)
# (key, minimum) for the closings block's integer settings.
_CLOSINGS_INT_MINIMUMS = (
    ("poll_interval_sec", 120),
    ("morning_interval_sec", 60),
    ("parentsquare_interval_sec", 600),
    ("request_timeout_sec", 1),
)
_FAR_END_INT_MINIMUMS = (
    ("poll_interval_sec", 30),
    ("first_check_sec", 0),
    ("alert_after_min", 0),
)
# (key, minimum) for the tutoring block's integer settings. The poll floor
# keeps the account-wide "Heavy" Dashboard budget safe from a typo'd "9".
_TUTORING_INT_MINIMUMS = (
    ("lead_minutes", 0),
    ("poll_interval_sec", 30),
    ("late_start_grace_min", 0),
    ("report_delay_min", 0),
    ("report_retry_min", 1),
    ("report_cutoff_min", 1),
    ("early_end_grace_min", 0),
    ("min_together_pct", 0),
)
KNOWN_DEVICE_KEYS = _field_names(DeviceConfig)
# Keys nothing reads, kept as notes for hand editors and exempt from the
# unknown-key warning, which exists to catch misspellings.
ANNOTATION_DEVICE_KEYS = {
    "model", "asset_id", "auto_answer_source",
    # Last dial-out probe outcome and time, for humans. Readiness reads the
    # `dialout_probes` table, which expires; nothing should read these.
    "dialout_probe", "dialout_probe_at",
}


def _valid_bool(block, key, default, label=None):
    """Return a JSON boolean, rejecting truthy non-booleans such as "false".
    ``label`` names the device entry in errors."""
    if key not in block:
        return default
    value = block[key]
    if type(value) is not bool:
        name = label or key
        raise ConfigError(
            f"{name} must be a JSON boolean (true or false), got {value!r}"
        )
    return value


def _valid_layout(block, key):
    """A Pexip layout name, or "" for unset, checked against the fallback
    list at load rather than failing at provisioning time."""
    value = block.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"pexip.{key} must be a string (a Pexip layout name).")
    value = value.strip()
    if not value:
        return ""
    if value not in PEXIP_LAYOUT_VALUES:
        raise ConfigError(
            f"pexip.{key} is not a known Pexip layout: {value!r}.\n\n"
            f"Valid values: {', '.join(sorted(PEXIP_LAYOUT_VALUES))}"
        )
    return value


def _load_tutoring(raw, warnings):
    """The optional "tutoring" block. Absent or null gives the defaults; bad
    numbers are fatal at load. Credentials are only trimmed."""
    if raw is None:
        return TutoringConfig()
    if not isinstance(raw, dict):
        raise ConfigError('The "tutoring" block must be an object.')
    # "zoom" here is the old credentials location, read by _load_zoom.
    unknown = set(raw.keys()) - KNOWN_TUTORING_KEYS - {"zoom"}
    if unknown:
        warnings.append(f"Unrecognised key(s) in tutoring block: "
                        f"{', '.join(sorted(unknown))}")
    defaults = TutoringConfig()
    values = {}
    for key, minimum in _TUTORING_INT_MINIMUMS:
        value = raw.get(key, getattr(defaults, key))
        # bool is an int to Python; true is not a number of minutes.
        if type(value) is not int:
            raise ConfigError(
                f"tutoring.{key} must be a whole number, got {value!r}")
        if value < minimum:
            raise ConfigError(
                f"tutoring.{key} must be >= {minimum}, got {value}")
        values[key] = value
    if values["report_cutoff_min"] <= values["report_delay_min"]:
        raise ConfigError(
            "tutoring.report_cutoff_min must be later than report_delay_min "
            f"(got cutoff {values['report_cutoff_min']}, delay "
            f"{values['report_delay_min']}): the cutoff is when the monitor "
            "stops waiting for Zoom's report.")
    if values["min_together_pct"] > 100:
        raise ConfigError(
            "tutoring.min_together_pct must be <= 100, got "
            f"{values['min_together_pct']}: it is a percentage of the "
            "scheduled session (0 turns the check off).")

    return TutoringConfig(
        enabled=_valid_bool(raw, "enabled", True, label="tutoring.enabled"),
        **values)


def _load_far_end(raw, warnings):
    """The optional "far_end" block. Absent or null gives the defaults; bad
    numbers are fatal at load."""
    if raw is None:
        return FarEndConfig()
    if not isinstance(raw, dict):
        raise ConfigError('The "far_end" block must be an object.')
    unknown = set(raw.keys()) - KNOWN_FAR_END_KEYS
    if unknown:
        warnings.append(f"Unrecognised key(s) in far_end block: "
                        f"{', '.join(sorted(unknown))}")
    defaults = FarEndConfig()
    values = {}
    for key, minimum in _FAR_END_INT_MINIMUMS:
        value = raw.get(key, getattr(defaults, key))
        if type(value) is not int:
            raise ConfigError(
                f"far_end.{key} must be a whole number, got {value!r}")
        if value < minimum:
            raise ConfigError(
                f"far_end.{key} must be >= {minimum}, got {value}")
        values[key] = value
    return FarEndConfig(
        enabled=_valid_bool(raw, "enabled", True, label="far_end.enabled"),
        **values)


def _load_closings(raw, warnings):
    """The optional "closings" block. Unlike every other block, nothing here
    raises: a bad value warns and falls back to its default, and a bad mode
    runs as "off", so a typo on deploy day cannot stop dialling."""
    defaults = ClosingsConfig(mode="off")
    if raw is None:
        return defaults
    if not isinstance(raw, dict):
        warnings.append('The "closings" block must be an object; the '
                        'closings watcher is off.')
        return ClosingsConfig(mode="off")
    unknown = set(raw.keys()) - KNOWN_CLOSINGS_KEYS
    if unknown:
        warnings.append(f"Unrecognised key(s) in closings block: "
                        f"{', '.join(sorted(unknown))}")
    values = {}
    mode = raw.get("mode", defaults.mode)
    norm = mode.strip().lower() if isinstance(mode, str) else None
    if norm not in CLOSINGS_MODES:
        warnings.append(f"closings.mode must be \"off\" or \"shadow\" (there "
                        f"is no auto mode), got {mode!r}; running as off.")
        norm = "off"
    values["mode"] = norm
    for key, minimum in _CLOSINGS_INT_MINIMUMS:
        value = raw.get(key, getattr(defaults, key))
        if type(value) is not int or value < minimum:
            warnings.append(f"closings.{key} must be a whole number >= "
                            f"{minimum}, got {value!r}; using "
                            f"{getattr(defaults, key)}.")
            value = getattr(defaults, key)
        values[key] = value
    for key in ("decision_deadline", "delay_base_time"):
        value = raw.get(key, getattr(defaults, key))
        if not isinstance(value, str) or hhmm_to_minutes(value) is None:
            warnings.append(f'closings.{key} must be "HH:MM", got {value!r}; '
                            f"using {getattr(defaults, key)}.")
            value = getattr(defaults, key)
        values[key] = value
    names = raw.get("names", {})
    clean = {}
    if not isinstance(names, dict):
        warnings.append("closings.names must be an object of {district: "
                        "[exact names]}; ignored.")
    else:
        for district, listed in names.items():
            if isinstance(listed, str):
                listed = [listed]
            if not isinstance(listed, list) or not all(
                    isinstance(n, str) and n.strip() for n in listed):
                warnings.append(f"closings.names[{district!r}] must be a list "
                                "of names; ignored.")
                continue
            clean[str(district)] = list(listed)
    values["names"] = clean
    harmless = raw.get("harmless_qualifiers", [])
    if not isinstance(harmless, list) or not all(
            isinstance(q, str) for q in harmless):
        warnings.append("closings.harmless_qualifiers must be a list of "
                        "strings; ignored.")
        harmless = []
    values["harmless_qualifiers"] = list(harmless)
    return ClosingsConfig(**values)


def _load_zoom(raw, warnings):
    """The top-level `zoom` block. The old location, `tutoring.zoom`, is
    still read when there is no top-level block, with a warning."""
    tutoring = raw.get("tutoring")
    legacy = tutoring.get("zoom") if isinstance(tutoring, dict) else None
    if raw.get("zoom") is not None:
        if legacy is not None:
            warnings.append("tutoring.zoom is ignored: the top-level zoom "
                            "block replaces it. Delete tutoring.zoom.")
        return _zoom_credentials(raw["zoom"], "zoom", warnings)
    if legacy is not None:
        warnings.append('tutoring.zoom is deprecated: move it to a top-level '
                        '"zoom" block (same keys).')
        return _zoom_credentials(legacy, "tutoring.zoom", warnings)
    return ZoomConfig()


def _zoom_credentials(zoom_raw, label, warnings):
    """A Zoom credential block as trimmed strings; `label` is where it sits
    in the file, for the messages."""
    if not isinstance(zoom_raw, dict):
        raise ConfigError(f"{label} must be an object.")
    unknown = set(zoom_raw.keys()) - KNOWN_ZOOM_KEYS
    if unknown:
        warnings.append(f"Unrecognised key(s) in {label} block: "
                        f"{', '.join(sorted(unknown))}")
    parts = {}
    for key in KNOWN_ZOOM_KEYS:
        value = zoom_raw.get(key)
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ConfigError(f"{label}.{key} must be a string.")
        parts[key] = value.strip()
    zoom = ZoomConfig(**parts)
    if any(parts.values()) and not zoom.configured():
        # Half a credential set behaves like none; say so.
        missing = sorted(k for k, v in parts.items() if not v)
        warnings.append(
            f"{label} is incomplete (missing {', '.join(missing)}): Zoom "
            "will be treated as not configured.")
    return zoom


def _load_web(raw, warnings):
    """The optional "web" block. Absent or null leaves WebConfig empty so
    command-line tools can still load config; create_app refuses to start
    the web server without it."""
    if raw is None:
        return WebConfig()
    if not isinstance(raw, dict):
        raise ConfigError('The "web" block must be an object.')
    unknown = set(raw.keys()) - KNOWN_WEB_KEYS
    if unknown:
        warnings.append(f"Unrecognised key(s) in web block: "
                        f"{', '.join(sorted(unknown))}")
    parts = {}
    for key in ("secret_key", "api_token", "deploy_token"):
        value = raw.get(key)
        if value is None:
            parts[key] = ""
            continue
        if not isinstance(value, str):
            raise ConfigError(f"web.{key} must be a string.")
        parts[key] = value.strip()

    raw_users = raw.get("users")
    users = []
    if raw_users is not None:
        if not isinstance(raw_users, list):
            raise ConfigError("web.users must be a list of user objects.")
        seen = set()
        valid_roles = ", ".join(sorted(ROLES))
        for idx, entry in enumerate(raw_users):
            if not isinstance(entry, dict):
                raise ConfigError(f"web.users[{idx}] must be an object.")
            unknown_user = set(entry.keys()) - KNOWN_WEB_USER_KEYS
            if unknown_user:
                warnings.append(
                    f"Unrecognised key(s) in web.users[{idx}]: "
                    f"{', '.join(sorted(unknown_user))}"
                )
            username = entry.get("username")
            if not isinstance(username, str) or not username.strip():
                raise ConfigError(
                    f"web.users[{idx}].username must be a non-empty string."
                )
            username = username.strip()
            if username in seen:
                raise ConfigError(
                    f"Duplicate username in web.users: {username!r}."
                )
            seen.add(username)

            password_hash = entry.get("password_hash")
            if not isinstance(password_hash, str) or not password_hash.strip():
                raise ConfigError(
                    f"web.users[{idx}].password_hash must be a non-empty string."
                )

            role = entry.get("role")
            if not isinstance(role, str) or role.strip() not in ROLES:
                raise ConfigError(
                    f"web.users[{idx}].role must be one of: {valid_roles}."
                )
            enabled = entry.get("enabled", True)
            if type(enabled) is not bool:
                raise ConfigError(f"web.users[{idx}].enabled must be a boolean.")
            permissions = entry.get("permissions", [])
            if (not isinstance(permissions, list)
                    or any(not isinstance(p, str) or p not in TUTORING_PERMISSIONS
                           for p in permissions)):
                raise ConfigError(f"web.users[{idx}].permissions must be a list of known tutoring permissions.")
            users.append(WebUserConfig(
                username=username,
                password_hash=password_hash.strip(),
                role=role.strip(),
                enabled=enabled,
                permissions=tuple(sorted(set(permissions))),
            ))

    deploy_from = raw.get("deploy_from") or []
    if (not isinstance(deploy_from, list)
            or not all(isinstance(ip, str) and ip.strip() for ip in deploy_from)):
        raise ConfigError("web.deploy_from must be a list of IP address strings.")
    if parts["deploy_token"] and len(parts["deploy_token"]) < 32:
        raise ConfigError("web.deploy_token must be at least 32 characters.")
    if parts["api_token"] and len(parts["api_token"]) < 32:
        warnings.append(
            "web.api_token is shorter than 32 characters. Replace it with "
            "a token of at least 32 characters; web startup/reload will "
            "refuse it in 2.16.0."
        )
    timeouts = {}
    for key, default in (("session_max_age_sec", 43200), ("session_idle_sec", 7200)):
        value = raw.get(key, default)
        if type(value) is not int or not 60 <= value <= 31 * 86400:
            raise ConfigError(f"web.{key} must be an integer from 60 to 2678400.")
        timeouts[key] = value
    tokens = []
    names, values = set(), {parts["api_token"]} if parts["api_token"] else set()
    raw_tokens = raw.get("api_tokens", [])
    known_scopes = set(API_SCOPE_ENDPOINTS) | TUTORING_PERMISSIONS | {"operator"}
    if not isinstance(raw_tokens, list):
        raise ConfigError("web.api_tokens must be a list of named token objects.")
    for entry in raw_tokens:
        if not isinstance(entry, dict) or set(entry) - {"name", "token", "scopes", "enabled"}:
            raise ConfigError("web.api_tokens entries require name, token, scopes and optional enabled.")
        name, token, scopes = entry.get("name"), entry.get("token"), entry.get("scopes", [])
        enabled = entry.get("enabled", True)
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or name in names:
            raise ConfigError("web.api_tokens names must be unique non-empty strings up to 80 characters.")
        if (not isinstance(token, str) or not token.strip() or token.strip() in values
                or token.strip() == parts["deploy_token"]):
            raise ConfigError("web.api_tokens values must be non-empty and distinct from every other API token.")
        if (not isinstance(scopes, list) or any(not isinstance(s, str) or s not in known_scopes for s in scopes)
                or type(enabled) is not bool):
            raise ConfigError("web.api_tokens scopes must be known capabilities and enabled must be boolean.")
        names.add(name)
        values.add(token.strip())
        tokens.append(WebAPITokenConfig(name, token.strip(), tuple(sorted(set(scopes))), enabled))
        if len(token.strip()) < 32:
            warnings.append("A named web.api_tokens credential is shorter than 32 characters; web startup/reload will refuse it.")
    if parts["api_token"] and parts["api_token"] == parts["deploy_token"]:
        raise ConfigError("web.api_token and web.deploy_token must be different credentials.")
    targets = raw.get("diagnostic_targets", [])
    if not isinstance(targets, list):
        raise ConfigError("web.diagnostic_targets must be a list of IP addresses or CIDR networks.")
    for target in targets:
        try:
            if not isinstance(target, str):
                raise ValueError()
            ipaddress.ip_network(target, strict=False)
        except ValueError as exc:
            raise ConfigError("web.diagnostic_targets must contain IP addresses or CIDR networks, not hostnames.") from exc
    return WebConfig(
        secret_key=parts["secret_key"],
        api_token=parts["api_token"],
        users=users,
        deploy_token=parts["deploy_token"],
        deploy_from=[ip.strip() for ip in deploy_from],
        api_tokens=tokens,
        diagnostic_targets=list(targets),
        **timeouts,
    )


_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_UPGRADE_INT_RANGES = (("no_class_within_min", 0, 240),
                       ("health_timeout_sec", 30, 900),
                       ("keep_versions", 1, 10))


def _load_upgrade(raw, warnings):
    """The optional "upgrade" block (#551). Absent or null gives the
    defaults; a bad value is fatal at load."""
    if raw is None:
        return UpgradeConfig()
    if not isinstance(raw, dict):
        raise ConfigError('The "upgrade" block must be an object.')
    unknown = set(raw.keys()) - _field_names(UpgradeConfig)
    if unknown:
        warnings.append(f"Unrecognised key(s) in upgrade block: "
                        f"{', '.join(sorted(unknown))}")
    defaults = UpgradeConfig()
    values = {}
    for key, low, high in _UPGRADE_INT_RANGES:
        value = raw.get(key, getattr(defaults, key))
        if type(value) is not int or not low <= value <= high:
            raise ConfigError(f"upgrade.{key} must be a whole number from "
                              f"{low} to {high}, got {value!r}")
        values[key] = value
    cutoff = raw.get("window_morning_cutoff", defaults.window_morning_cutoff)
    if not isinstance(cutoff, str) or not _HHMM_RE.match(cutoff):
        raise ConfigError("upgrade.window_morning_cutoff must be HH:MM, got "
                          f"{cutoff!r}")
    return UpgradeConfig(window_morning_cutoff=cutoff, **values)


def _string_list(raw, key, label, warnings):
    """A list of non-empty strings; anything else warns and is dropped."""
    value = raw.get(key, [])
    if not isinstance(value, list):
        warnings.append(f"{label}.{key} must be a list; ignored")
        return []
    kept = [item.strip() for item in value if isinstance(item, str) and item.strip()]
    if len(kept) != len(value):
        warnings.append(f"{label}.{key}: entries that are not non-empty strings were ignored")
    return kept


def _load_http_feedback(raw, warnings):
    """The optional "http_feedback" block. Absent, null or bad: no server
    is retired. Never fatal, so it cannot stop the service starting."""
    if raw is None:
        return HttpFeedbackConfig()
    if not isinstance(raw, dict):
        warnings.append('The "http_feedback" block must be an object; ignored')
        return HttpFeedbackConfig()
    unknown = set(raw) - {"retired_servers"}
    if unknown:
        warnings.append(f"Unrecognised key(s) in http_feedback block: "
                        f"{', '.join(sorted(unknown))}")
    entries = raw.get("retired_servers", [])
    if not isinstance(entries, list):
        warnings.append("http_feedback.retired_servers must be a list; ignored")
        return HttpFeedbackConfig()
    servers = []
    for i, entry in enumerate(entries):
        label = f"http_feedback.retired_servers[{i}]"
        if not isinstance(entry, dict) or set(entry) - {"hosts", "reason"}:
            warnings.append(f"{label} must be an object with hosts and reason; ignored")
            continue
        hosts = tuple(h.lower() for h in _string_list(entry, "hosts", label, warnings))
        reason = entry.get("reason")
        if not hosts or not isinstance(reason, str) or not reason.strip():
            warnings.append(f"{label} needs hosts and a reason; ignored")
            continue
        servers.append(RetiredFeedbackServer(hosts=hosts, reason=reason.strip()))
    return HttpFeedbackConfig(retired_servers=tuple(servers))


def _load_fleet_policy(raw, warnings):
    """The optional "fleet_policy" block. Absent, null or bad: the neutral
    policy. Never fatal; a bad pattern warns and is dropped."""
    if raw is None:
        return FleetPolicyConfig()
    if not isinstance(raw, dict):
        warnings.append('The "fleet_policy" block must be an object; ignored')
        return FleetPolicyConfig()
    unknown = set(raw) - _field_names(FleetPolicyConfig)
    if unknown:
        warnings.append(f"Unrecognised key(s) in fleet_policy block: "
                        f"{', '.join(sorted(unknown))}")
    patterns = []
    for text in _string_list(raw, "volatile_settings", "fleet_policy", warnings):
        try:
            patterns.append(re.compile(text))
        except re.error as exc:
            warnings.append(f"fleet_policy.volatile_settings: bad pattern {text!r} ({exc}); ignored")
    warning = raw.get("listenport_warning", "")
    if not isinstance(warning, str):
        warnings.append("fleet_policy.listenport_warning must be a string; ignored")
        warning = ""
    return FleetPolicyConfig(
        suppressed_diagnostics=tuple(_string_list(
            raw, "suppressed_diagnostics", "fleet_policy", warnings)),
        volatile_settings=tuple(patterns),
        listenport_warning=warning.strip(),
        closure_excluded_schools=tuple(_string_list(
            raw, "closure_excluded_schools", "fleet_policy", warnings)))


ZOOM_STATUS_MIN_INTERVAL_SEC = 60


def _load_zoom_status(raw, warnings):
    """The optional "zoom_status" block (#570). Absent or null: off. Never
    fatal: a bad value warns and keeps its default, and a bad block is off,
    so a typo cannot stop the service starting."""
    if raw is None:
        return ZoomStatusConfig()
    if not isinstance(raw, dict):
        warnings.append('The "zoom_status" block must be an object; ignored')
        return ZoomStatusConfig()
    defaults = ZoomStatusConfig(enabled=True)
    unknown = set(raw) - _field_names(ZoomStatusConfig)
    if unknown:
        warnings.append(f"Unrecognised key(s) in zoom_status block: "
                        f"{', '.join(sorted(unknown))}")
    values = {}
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        warnings.append(f"zoom_status.enabled must be true or false, got "
                        f"{enabled!r}; the watcher is off")
        enabled = False
    values["enabled"] = enabled
    url = raw.get("url", defaults.url)
    if not isinstance(url, str) or not url.startswith("https://"):
        warnings.append(f"zoom_status.url must be an https:// URL, got {url!r}; "
                        "using the default")
        url = defaults.url
    values["url"] = url
    for key in ("component_id", "component_name"):
        value = raw.get(key, getattr(defaults, key))
        if not isinstance(value, str):
            warnings.append(f"zoom_status.{key} must be a string; using the default")
            value = getattr(defaults, key)
        values[key] = value.strip()
    if not values["component_id"] and not values["component_name"]:
        warnings.append("zoom_status needs component_id or component_name; "
                        "using the defaults")
        values["component_id"] = defaults.component_id
        values["component_name"] = defaults.component_name
    for key, minimum in (("poll_interval_sec", ZOOM_STATUS_MIN_INTERVAL_SEC),
                         ("request_timeout_sec", 1)):
        value = raw.get(key, getattr(defaults, key))
        if type(value) is not int or value < minimum:
            warnings.append(f"zoom_status.{key} must be a whole number >= "
                            f"{minimum}, got {value!r}; using the default")
            value = getattr(defaults, key)
        values[key] = value
    return ZoomStatusConfig(**values)


def _load_connection_types(raw, warnings):
    """The optional "connection_types" list. Absent, null or bad: none.
    Never fatal; a bad entry warns and is dropped."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        warnings.append('"connection_types" must be a list; ignored')
        return ()
    types, seen = [], set()
    for i, entry in enumerate(raw):
        label = f"connection_types[{i}]"
        if not isinstance(entry, dict):
            warnings.append(f"{label} must be an object; ignored")
            continue
        unknown = set(entry) - {"key", "label", "title", "name_pattern", "domains"}
        if unknown:
            warnings.append(f"Unrecognised key(s) in {label}: {', '.join(sorted(unknown))}")
        key, text = entry.get("key"), entry.get("label")
        if (not isinstance(key, str) or not _CONNECTION_KEY_RE.match(key)
                or key in BUILTIN_CONNECTION_KEYS or key in seen):
            warnings.append(f"{label}.key must be a new lower-case word, not "
                            f"{', '.join(BUILTIN_CONNECTION_KEYS)}; ignored")
            continue
        if not isinstance(text, str) or not text.strip():
            warnings.append(f"{label}.label must be a non-empty string; ignored")
            continue
        pattern = entry.get("name_pattern")
        if pattern is not None:
            try:
                pattern = re.compile(pattern, re.IGNORECASE)
            except (re.error, TypeError) as exc:
                warnings.append(f"{label}.name_pattern is not a pattern ({exc}); ignored")
                continue
        domains = tuple(d.lower().strip(".")
                        for d in _string_list(entry, "domains", label, warnings))
        if pattern is None and not domains:
            warnings.append(f"{label} needs a name_pattern or domains; ignored")
            continue
        title = entry.get("title", "")
        seen.add(key)
        types.append(ConnectionType(key=key, label=text.strip(),
                                    title=title.strip() if isinstance(title, str) else "",
                                    name_pattern=pattern, domains=domains))
    return tuple(types)


def _load_fallback(raw):
    """Explicit operator-approved room routes; invalid prerequisites fail closed."""
    if raw is None:
        return FallbackConfig()
    if not isinstance(raw, dict) or set(raw) - {"enabled", "routes"}:
        raise ConfigError("fallback must contain only enabled and routes")
    enabled = _valid_bool(raw, "enabled", False, label="fallback.enabled")
    entries = raw.get("routes", [])
    if not isinstance(entries, list):
        raise ConfigError("fallback.routes must be an array")
    routes, pairs = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - _field_names(FallbackRoute):
            raise ConfigError("fallback route has unknown fields; destinations come from configured rooms")
        for name in ("caller", "callee"):
            if not isinstance(entry.get(name), str) or not entry[name].strip():
                raise ConfigError(f"fallback route requires a {name} room name")
        pair = (entry["caller"], entry["callee"])
        if pair[0] == pair[1] or frozenset(pair) in pairs:
            raise ConfigError("fallback requires two different rooms and one route per room pair")
        pairs.add(frozenset(pair))
        path = entry.get("path", "registrar")
        if path not in ("registrar", "direct"):
            raise ConfigError("fallback path must be registrar or direct")
        network = _valid_bool(entry, "network_verified", False, label="fallback.network_verified")
        listen = _valid_bool(entry, "listen_port_verified", False, label="fallback.listen_port_verified")
        evidence, verified = entry.get("evidence", ""), entry.get("verified_at", "")
        if not isinstance(evidence, str) or not isinstance(verified, str):
            raise ConfigError("fallback evidence and verified_at must be strings")
        if verified:
            try:
                if date.fromisoformat(verified).isoformat() != verified:
                    raise ValueError
            except ValueError:
                raise ConfigError("fallback verified_at must be YYYY-MM-DD") from None
        if (network or listen) and (not evidence.strip() or not verified):
            raise ConfigError("verified fallback prerequisites require an evidence note and date")
        routes.append(FallbackRoute(*pair, path, network, listen, verified, evidence))
    return FallbackConfig(enabled, routes)


def load_config(path: Path = CONFIG_PATH) -> SentinelConfig:
    """Load and validate sentinel_config.json. Raises ConfigError on
    problems the caller should surface to the user."""
    if not path.exists():
        raise ConfigError(
            f"Config file not found:\n{path}\n\n"
            "Create sentinel_config.json next to dl_sentinel.py (see the "
            "App Spec §4 for the format)."
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"Config file is not valid JSON:\n{e}") from e

    if not isinstance(raw, dict):
        raise ConfigError("Top-level config must be a JSON object.")

    warnings = []

    unknown_top = set(raw.keys()) - KNOWN_TOP_KEYS
    if unknown_top:
        warnings.append(f"Unrecognised top-level key(s): {', '.join(sorted(unknown_top))}")

    # Numeric coercions & range checks
    val_poll = raw.get("poll_interval_sec", 60)
    try:
        poll_interval_sec = int(val_poll)
    except (ValueError, TypeError):
        raise ConfigError(f"poll_interval_sec must be an integer, got {val_poll!r}") from None
    if poll_interval_sec < 5:
        raise ConfigError(f"poll_interval_sec must be >= 5, got {poll_interval_sec}")

    school_hours = raw.get("school_hours", "07:30-15:30")
    if not isinstance(school_hours, str):
        raise ConfigError(f"school_hours must be a string, got {school_hours!r}")
    try:
        parts = school_hours.split("-")
        if len(parts) != 2:
            raise ValueError
        h1, m1 = [int(x) for x in parts[0].split(":")]
        h2, m2 = [int(x) for x in parts[1].split(":")]
        if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
            raise ValueError
        if (h1 * 60 + m1) >= (h2 * 60 + m2):
            raise ValueError
    except Exception:
        raise ConfigError(f'school_hours must be "HH:MM-HH:MM" with start earlier than end, got {school_hours!r}') from None

    timezone = raw.get("timezone", DEFAULT_TIMEZONE)
    if not isinstance(timezone, str):
        raise ConfigError(f"timezone must be a string, got {timezone!r}")
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(timezone)
    except Exception:
        try:
            ZoneInfo("UTC")
        except Exception:
            raise ConfigError(
                "no timezone database available — install the tzdata package "
                "(pip install tzdata); required on Windows"
            ) from None
        raise ConfigError(f"timezone is not a valid IANA timezone string, got {timezone!r}") from None

    scheduling_enabled = _valid_bool(
        raw, "scheduling_enabled", True)

    raw_dial_direction = raw.get("dial_direction", DEFAULT_DIAL_DIRECTION)
    if not isinstance(raw_dial_direction, str):
        raise ConfigError(f"dial_direction must be a string, got {raw_dial_direction!r}")
    dial_direction = raw_dial_direction.strip().lower()
    if dial_direction not in DIAL_DIRECTIONS:
        raise ConfigError(
            f"dial_direction is not a valid dial direction: {raw_dial_direction!r}.\n\n"
            f"Valid values: {', '.join(sorted(DIAL_DIRECTIONS))}"
        )

    pexip = None
    if "pexip" in raw and raw["pexip"] is not None:
        p = raw["pexip"]
        if not isinstance(p, dict):
            raise ConfigError('The "pexip" block must be an object.')
        unknown_pex = set(p.keys()) - KNOWN_PEXIP_KEYS
        if unknown_pex:
            warnings.append(f"Unrecognised key(s) in pexip block: {', '.join(sorted(unknown_pex))}")
        if not p.get("address"):
            raise ConfigError('The "pexip" block needs an "address" (Management Node URL).')
        if not isinstance(p.get("address"), str):
            raise ConfigError('pexip.address must be a string.')
        pexip = PexipConfig(
            address=p["address"].rstrip("/"),
            username=str(p.get("username", "")),
            password=str(p.get("password", "")),
            verify_tls=_valid_bool(p, "verify_tls", True,
                                   label="pexip.verify_tls"),
            system_location=str(p.get("system_location", "")).strip(),
            sip_domain=str(p.get("sip_domain", "")).strip(),
            default_host_view=_valid_layout(p, "default_host_view"),
            default_guest_view=_valid_layout(p, "default_guest_view"),
        )

    # Without Pexip nothing can dial a room, so the rooms dial their classes.
    # Only an explicit "pexip" is worth a warning; the default just follows.
    if pexip is None and dial_direction == DIAL_DIRECTION_PEXIP:
        if "dial_direction" in raw:
            warnings.append(
                'dial_direction "pexip" needs the "pexip" block, which is '
                'absent; using "codec", so each room dials its class.')
        dial_direction = DIAL_DIRECTION_CODEC

    day_start, day_end = "07:00", "17:00"
    if "schedule_view" in raw and raw["schedule_view"] is not None:
        v = raw["schedule_view"]
        if not isinstance(v, dict):
            raise ConfigError('The "schedule_view" block must be an object.')
        unknown_view = set(v.keys()) - KNOWN_SCHEDULE_VIEW_KEYS
        if unknown_view:
            warnings.append(f"Unrecognised key(s) in schedule_view block: {', '.join(sorted(unknown_view))}")
        day_start = str(v.get("day_start", day_start))
        day_end = str(v.get("day_end", day_end))
        if hhmm_to_minutes(day_start) is None:
            raise ConfigError('schedule_view.day_start must be "HH:MM".')
        if hhmm_to_minutes(day_end) is None:
            raise ConfigError('schedule_view.day_end must be "HH:MM".')
        if hhmm_to_minutes(day_end) <= hhmm_to_minutes(day_start):
            raise ConfigError("schedule_view.day_end must be later than day_start.")

    display_names = {}
    if "display_names" in raw and raw["display_names"] is not None:
        dn = raw["display_names"]
        if not isinstance(dn, dict):
            raise ConfigError('The "display_names" block must be an object mapping full names to short display names.')
        for k, v in dn.items():
            if not isinstance(v, str):
                warnings.append(f"display_names[{k!r}] must be a string, got {v!r} — entry ignored")
                continue
            display_names[k] = v

    tutoring = _load_tutoring(raw.get("tutoring"), warnings)
    zoom = _load_zoom(raw, warnings)
    far_end = _load_far_end(raw.get("far_end"), warnings)
    closings = _load_closings(raw.get("closings"), warnings)
    web = _load_web(raw.get("web"), warnings)
    upgrade = _load_upgrade(raw.get("upgrade"), warnings)
    fallback = _load_fallback(raw.get("fallback"))
    http_feedback = _load_http_feedback(raw.get("http_feedback"), warnings)
    fleet_policy = _load_fleet_policy(raw.get("fleet_policy"), warnings)
    connection_types = _load_connection_types(raw.get("connection_types"), warnings)
    zoom_status = _load_zoom_status(raw.get("zoom_status"), warnings)

    cfg = SentinelConfig(
        poll_interval_sec=poll_interval_sec,
        school_hours=school_hours,
        timezone=timezone,
        scheduling_enabled=scheduling_enabled,
        dial_direction=dial_direction,
        pexip=pexip,
        schedule_day_start=day_start,
        schedule_day_end=day_end,
        display_names=display_names,
        tutoring=tutoring,
        zoom=zoom,
        far_end=far_end,
        closings=closings,
        web=web,
        upgrade=upgrade,
        fallback=fallback,
        http_feedback=http_feedback,
        fleet_policy=fleet_policy,
        connection_types=connection_types,
        zoom_status=zoom_status,
        raw_path=path,
        warnings=warnings,
    )

    devices_raw = raw.get("devices")
    if not isinstance(devices_raw, list):
        raise ConfigError('Config must contain a "devices" array.')
    if not devices_raw:
        raise ConfigError("Config loaded but contains zero devices.")

    seen_names = set()
    devices = []
    for i, d in enumerate(devices_raw):
        if not isinstance(d, dict):
            raise ConfigError(f"Device #{i} must be an object.")

        name = d.get("name")
        if not name or not isinstance(name, str):
            raise ConfigError(f"Device #{i} is missing required string field 'name'")
        if name in seen_names:
            raise ConfigError(f"Duplicate device name {name!r}")
        seen_names.add(name)

        unknown_dev = set(d.keys()) - KNOWN_DEVICE_KEYS - ANNOTATION_DEVICE_KEYS
        if unknown_dev:
            warnings.append(f"Device '{name}' carries unrecognised key(s): {', '.join(sorted(unknown_dev))}")

        ip = d.get("ip")
        if "ip" not in d or not isinstance(ip, str):
            raise ConfigError(f"Device #{i} ({name}) is missing required string field 'ip'")

        val_dev_port = d.get("port", 443)
        try:
            dev_port = int(val_dev_port)
        except (ValueError, TypeError):
            raise ConfigError(f"Device #{i} ({name}) port must be an integer, got {val_dev_port!r}") from None
        if not (1 <= dev_port <= 65535):
            raise ConfigError(f"Device #{i} ({name}) port must be between 1 and 65535, got {dev_port}")

        protocol = d.get("protocol", "auto")
        if protocol not in ("auto", "https", "http"):
            raise ConfigError(f"Device #{i} ({name}) protocol must be 'auto', 'https', or 'http', got {protocol!r}")

        dtype = d.get("type", "codec")
        if dtype not in ("codec", "generic"):
            raise ConfigError(f"Device #{i} ({name}) type must be 'codec' or 'generic', got {dtype!r}")

        dev = DeviceConfig(
            name=name,
            school=str(d.get("school", "Unassigned")),
            ip=ip,
            port=dev_port,
            protocol=protocol,
            username=str(d.get("username", "")),
            password=str(d.get("password", "")),
            sip_uri=str(d.get("sip_uri", "")),
            type=dtype,
            monitor=_valid_bool(
                d, "monitor", True,
                label=f"devices[{i}] ({name}).monitor"),
            auto_answer=_valid_bool(
                d, "auto_answer", False,
                label=f"devices[{i}] ({name}).auto_answer"),
            mute_on_connect=_valid_bool(
                d, "mute_on_connect", False,
                label=f"devices[{i}] ({name}).mute_on_connect"),
        )
        devices.append(dev)

    cfg.devices = devices

    if pexip is not None and not pexip.sip_domain:
        domains = Counter(
            dev.sip_uri.split("@", 1)[1].lower()
            for dev in devices
            if dev.sip_uri and "@" in dev.sip_uri and dev.sip_uri.split("@", 1)[1]
        )
        if domains:
            pexip.sip_domain = domains.most_common(1)[0][0]

    # system_location is required by the dial API. Fatal only when some
    # room is eligible for dial-out; a monitoring-only install needs none.
    if pexip is not None and not pexip.system_location:
        eligible = [dev.name for dev in devices
                    if (dev.sip_uri or "").strip() and dev.auto_answer]
        if eligible:
            raise ConfigError(
                'The "pexip" block needs a "system_location": '
                f"{len(eligible)} room(s) are eligible for Pexip dial-out "
                f"(sip_uri + auto_answer, e.g. {eligible[0]!r}) and the "
                "Management Node refuses a dial that names neither a node "
                "nor a location.\n\n"
                "Set it to a location that exists on the node — "
                "tools/pexip_routing_report.py lists them."
            )
        warnings.append(
            "pexip.system_location is empty: Pexip dial-out would be refused. "
            "Harmless today — no device has both sip_uri and auto_answer — "
            "but set it before enabling either."
        )

    return cfg


def persist_device_monitor(path: Path, device_name: str, monitor: bool):
    """Rewrite one device's "monitor" flag in sentinel_config.json.

    Edits the raw JSON so everything else in the file survives, and swaps
    in a temp file with os.replace so a crash cannot leave it half-written.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"Could not read config file {path}: {e}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"Config file is not valid JSON:\n{e}") from e

    devices_raw = raw.get("devices")
    if not isinstance(devices_raw, list):
        raise ConfigError('Config must contain a "devices" array.')
    entry = next((d for d in devices_raw
                  if isinstance(d, dict) and d.get("name") == device_name),
                 None)
    if entry is None:
        raise ConfigError(f"Device {device_name!r} is not in the config file.")
    entry["monitor"] = bool(monitor)

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent),
                                    prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2)
            f.write("\n")
        os.replace(tmp_name, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
