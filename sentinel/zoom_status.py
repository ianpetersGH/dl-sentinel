"""ZoomStatusWatcher: Zoom's public status feed, for the room connector (#570).

Each pass fetches Zoom's Statuspage v2 summary through the shared HTTP
helper (bounded body, same-origin redirects only) and reads one component,
the Conference Room Connector that rooms join Zoom meetings through.

- Not operational: one info alert per episode. The episode is kept in the
  settings table, so a restart neither repeats the alert nor forgets it,
  and an operator's acknowledgement is not undone by the next pass.
- Operational: the episode's open alert is resolved ("recovered").
- A failed fetch, an unreadable body or a status this module does not know
  is "unknown": it never reads as operational, never resolves an alert and
  never raises one. It is logged when it starts and when it changes.

It records no heartbeat and is not part of /healthz: Zoom's own trouble is
not a fault in Sentinel, and the upgrade health check relies on /healthz.
"""

import json
from datetime import datetime, timezone

from . import http
from .constants import SEV_INFO, USER_AGENT
from .periodic import PeriodicThread

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
EPISODE_KEY = "zoom_status.episode"
ALERT_TITLE = "Zoom status: room connector not operational"

OPERATIONAL = "operational"
NOT_OPERATIONAL = "not_operational"
UNKNOWN = "unknown"

# Statuspage's component statuses; anything else is unknown.
STATUS_WORDS = {
    "operational": "operational",
    "degraded_performance": "degraded performance",
    "partial_outage": "partial outage",
    "major_outage": "major outage",
    "under_maintenance": "under maintenance",
}

# When set, every watcher built without its own transport uses this. The
# test helpers set it to one that refuses, so no test reaches the internet.
TRANSPORT_OVERRIDE = None


def _default_transport(*args, **kwargs):
    if TRANSPORT_OVERRIDE is not None:
        return TRANSPORT_OVERRIDE(*args, **kwargs)
    return http.call(*args, **kwargs)


class ParseError(ValueError):
    """The body is not a Statuspage summary with the component in it."""


def find_component(summary, component_id, component_name):
    """The component dict: by id, else by an exact name that only one
    component carries. Raises ParseError when neither finds it."""
    if not isinstance(summary, dict):
        raise ParseError("not a JSON object")
    components = summary.get("components")
    if not isinstance(components, list):
        raise ParseError("no components list")
    components = [c for c in components if isinstance(c, dict)]
    if component_id:
        for c in components:
            if c.get("id") == component_id:
                return c
    if component_name:
        named = [c for c in components if c.get("name") == component_name]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise ParseError(f"{len(named)} components are named {component_name!r}")
    raise ParseError(f"component {component_id or component_name!r} not found")


def _open_items(summary, component_id):
    """Names of unresolved incidents and in-progress maintenance that list
    the component."""
    names = []
    for key, open_statuses in (("incidents", None),
                               ("scheduled_maintenances", {"in_progress", "verifying"})):
        items = summary.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if open_statuses is not None and item.get("status") not in open_statuses:
                continue
            if item.get("status") in ("resolved", "completed", "postmortem"):
                continue
            ids = {c.get("id") for c in item.get("components") or []
                   if isinstance(c, dict)}
            if component_id in ids and isinstance(item.get("name"), str):
                names.append(item["name"].strip())
    return names


def parse_summary(body, component_id, component_name):
    """bytes -> (state, raw status, component name, open incident names).
    Raises ParseError for anything that is not a usable summary."""
    try:
        summary = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ParseError(f"not JSON ({exc})") from None
    component = find_component(summary, component_id, component_name)
    status = component.get("status")
    if status not in STATUS_WORDS:
        raise ParseError(f"unrecognised status {status!r}")
    state = OPERATIONAL if status == "operational" else NOT_OPERATIONAL
    name = component.get("name") if isinstance(component.get("name"), str) else component_name
    return state, status, name, _open_items(summary, component.get("id"))


class ZoomStatusWatcher(PeriodicThread):
    label = "Zoom status watcher"

    def __init__(self, config, alerter, log_fn, db, *, transport=None,
                 clock=None):
        super().__init__("zoom-status",
                         lambda: self.config.zoom_status.poll_interval_sec)
        self.config = config
        self.alerter = alerter
        self.log = log_fn
        self.db = db
        self.transport = transport or _default_transport
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # The last pass, for diagnosis: state, status, error, checked_at.
        self.last = None
        self._last_unknown = None

    def start_note(self):
        return f" (every {self.config.zoom_status.poll_interval_sec}s)"

    def tick(self):
        self.apply(self.check())

    def check(self):
        """One fetch -> a result dict. Never raises; failure is unknown."""
        cfg = self.config.zoom_status
        out = {"state": UNKNOWN, "status": None, "component": cfg.component_name,
               "incidents": [], "error": None,
               "checked_at": self._clock().isoformat()}
        try:
            _status, _headers, body = self.transport(
                "GET", cfg.url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=cfg.request_timeout_sec, verify=True,
                max_bytes=MAX_RESPONSE_BYTES)
        except Exception as exc:
            out["error"] = f"fetch failed: {type(exc).__name__}: {exc}"[:300]
            return out
        try:
            (out["state"], out["status"], out["component"],
             out["incidents"]) = parse_summary(body, cfg.component_id,
                                               cfg.component_name)
        except Exception as exc:
            out["error"] = f"unreadable: {exc}"[:300]
        return out

    def apply(self, result):
        """Alert, resolve or do nothing for one result."""
        self.last = result
        state = result["state"]
        if state == UNKNOWN:
            if result["error"] != self._last_unknown:
                self.log(f"Zoom status: {result['component']} unknown "
                         f"({result['error']}); no alert raised or resolved.")
            self._last_unknown = result["error"]
            return
        self._last_unknown = None
        episode = self._episode()
        if state == OPERATIONAL:
            if episode is not None:
                self._resolve(result)
            return
        if episode is None:
            self._raise(result)
        elif episode.get("status") != result["status"]:
            self.log(f"Zoom status: {result['component']} now "
                     f"{STATUS_WORDS[result['status']]}.")
            episode["status"] = result["status"]
            self.db.set_setting(EPISODE_KEY, json.dumps(episode))

    def _episode(self):
        raw = self.db.get_setting(EPISODE_KEY)
        if raw is None:
            return None
        try:
            episode = json.loads(raw)
        except ValueError:
            episode = None
        return episode if isinstance(episode, dict) else {}

    def _raise(self, result):
        words = STATUS_WORDS[result["status"]]
        message = (f"Zoom's status page shows {result['component']} as {words}. "
                   "Rooms joining Zoom meetings may fail to connect or lose "
                   "media.")
        if result["incidents"]:
            message += " Zoom says: " + "; ".join(result["incidents"][:3]) + "."
        message += " Sentinel resolves this alert when Zoom reports it operational."
        # The episode first: if the alert write fails, the next pass does
        # not raise a second one.
        self.db.set_setting(EPISODE_KEY, json.dumps(
            {"status": result["status"], "since": result["checked_at"]}))
        self.alerter.notify(ALERT_TITLE, message, severity=SEV_INFO)

    def _resolve(self, result):
        ids = [a["id"] for a in self.db.alerts.active_service_alerts(ALERT_TITLE)]
        resolved = self.db.alerts.resolve_alerts(ids, how="recovered")
        self.db.delete_setting(EPISODE_KEY)
        self.log(f"Zoom status: {result['component']} operational again"
                 + (f"; resolved {resolved} alert(s)." if resolved else "."))
