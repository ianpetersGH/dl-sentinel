"""Zoom far-end check (#373): is a Zoom-bound room actually in the meeting?

For a Zoom-bound leg, "connected" means only that a call to the
`...@zoomcrc.com` address is up: the codec's call for a room dialling Zoom
direct, or Pexip's for an external site Pexip dials into Zoom. A room parked
at "waiting for the host to start this meeting", or held in a waiting room,
reads connected while it is connected to nobody. This thread asks Zoom's
Dashboard API about every connected Zoom-bound leg and records a far-end
state per leg:

    in_class      the room is a participant, in the meeting           OK
    waiting_room  the room is a participant, in the waiting room      WARN
    not_started   the meeting is on our account and not live          WARN
    absent        the meeting is live and the room is not in it       WARN
    unknown       no verdict: not our meeting, no credentials, or the
                  room could not be told apart from another SIP caller

A WARN shows on the class board and the room's alert card at once, and
alerts once it has lasted `far_end.alert_after_min` (0: never alerts). It
resolves when the room reads in_class, the leg is no longer connected, or
the class ends. `unknown` never alerts. Only meetings hosted on our Zoom
account are visible: a partner-hosted meeting reads unknown,
which is scope, not an error. Ownership is asked of the meeting itself
(FarEndZoomClient.on_account).

Observe-only: nothing here dials, hangs up or changes a leg's state.

Data minimisation: of each live participant, only SIP/H.323 devices are
kept, and of those only status, SIP URIs and name, for one in-memory match.
They are written to the log only when no room could be matched, so the
live test can see how Zoom presents a CRC caller.
"""

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from .constants import LEG_CONNECTED, LIVE_SESSION_STATES, SEV_INFO, SEV_WARNING
from .destinations import DestinationError, parse_zoom_crc
from .periodic import PeriodicThread
from .timeutil import now_utc, parse_observed_utc
from .zoom import (ZoomClient, ZoomError, ZoomIncomplete, ZoomNotFound,
                   ZoomNotLive, ZoomRateLimited, parse_zoom_time)

IN_CLASS = "in_class"
WAITING_ROOM = "waiting_room"
NOT_STARTED = "not_started"
ABSENT = "absent"
UNKNOWN = "unknown"
NOT_LIVE = "not_live"
UNAUTHORIZED = "unauthorized"
ACCOUNT_EXTERNAL = "account_external"

# The alert (and badge) title of each state that warns.
TITLES = {
    WAITING_ROOM: "Room in the Zoom waiting room",
    NOT_STARTED: "Zoom meeting not observed live",
    ABSENT: "Room not in the Zoom meeting",
}
FAR_END_TITLES = frozenset(TITLES.values())
IN_CLASS_TITLE = "In the Zoom meeting"
INFO_TITLES = {
    UNKNOWN: "Zoom join unverified",
    NOT_LIVE: "Zoom meeting no longer live",
    UNAUTHORIZED: "Zoom evidence not authorized",
    ACCOUNT_EXTERNAL: "Meeting outside our Zoom account",
}

NOT_CONFIGURED = "Zoom API not configured"
NOT_ON_ACCOUNT = "Meeting is not on our Zoom account"
UNIDENTIFIED = "Could not tell this room from the meeting's other SIP/H.323 callers"

# How long "on our account" is believed; "not ours" is re-checked sooner.
MEMBERSHIP_TTL = timedelta(hours=6)
NOT_OURS_TTL = timedelta(minutes=30)


# -- Zoom reads ---------------------------------------------------------

def _is_sip_device(record):
    device = str(record.get("device") or "").lower()
    return ("h.323" in device or "sip" in device
            or bool(record.get("sip_uri") or record.get("from_sip_uri")))


def _clean_uri(value):
    """A SIP URI as a bare lower-case `user@host` (no scheme, brackets or
    parameters), or "" for nothing."""
    text = str(value or "").strip().lower()
    if "<" in text and ">" in text:
        text = text[text.index("<") + 1:text.index(">")]
    text = text.removeprefix("sip:").removeprefix("sips:").removeprefix("h323:")
    return text.split(";")[0].strip()


def _clean_name(value):
    return " ".join(str(value or "").lower().split())


_NON_SIP_DEVICES = frozenset({"phone", "windows", "mac", "ios", "android"})


def sip_participants(records):
    """Raw Dashboard participant records -> the SIP/H.323 callers as
    {"status", "uris", "name"}: the minimisation step. Everyone else, and
    every other field, is dropped here. A caller that has left is dropped."""
    out = []
    for record in records or ():
        if not isinstance(record, dict):
            raise ZoomIncomplete("Zoom participant list contains an invalid record")
        if not _is_sip_device(record):
            if str(record.get("device") or "").lower() not in _NON_SIP_DEVICES:
                raise ZoomIncomplete("Zoom participant has no supported device identity")
            continue
        if record.get("leave_time"):
            continue
        uris = {u for u in (_clean_uri(record.get("sip_uri")),
                            _clean_uri(record.get("from_sip_uri"))) if u}
        out.append({
            "status": str(record.get("status") or "unknown"),
            "uris": uris,
            "name": _clean_name(record.get("user_name") or record.get("name")),
        })
    return out


class FarEndZoomClient(ZoomClient):
    """The three reads the far-end check makes, all Dashboard or meeting
    reads the tutoring monitor's scopes already cover."""

    def meeting_live(self, meeting_id):
        """True when the meeting is live now. A 404 cannot tell "not
        started" from "not ours"; on_account() tells those apart."""
        try:
            body = self._get(f"/metrics/meetings/{quote(str(meeting_id))}",
                             {"type": "live"})
        except ZoomNotFound:
            return False
        if parse_zoom_time(body.get("start_time")) is None:
            raise ZoomIncomplete("Zoom live meeting has no readable start time")
        return not bool(body.get("end_time"))

    def live_sip_participants(self, meeting_id):
        """The live meeting's SIP/H.323 callers (see sip_participants)."""
        try:
            records = self._paged(
                f"/metrics/meetings/{quote(str(meeting_id))}/participants",
                "participants", {"type": "live"})
        except ZoomNotFound as exc:
            raise ZoomNotLive("Zoom meeting disappeared during the roster read") from exc
        return sip_participants(records)


# -- matching -----------------------------------------------------------

def _hint_uris(hints):
    out = set()
    for hint in hints:
        uri = _clean_uri(hint)
        if uri:
            out.add(uri)
    return out


def _match_score(participant, uris, names):
    """Full URI outranks unique bare-user and exact-name evidence."""
    if participant["uris"] & uris:
        return 3
    users = {u.split("@")[0] for u in uris}
    if any(got.split("@")[0] in users for got in participant["uris"]):
        return 2
    return int(bool(participant["name"]) and participant["name"] in names)


def match_legs(targets, participants):
    """One verdict per target, from unique supported identity evidence.

    Equal counts are not identity: an unidentified SIP caller may be a
    different room. Ambiguous duplicates stay unknown irrespective of list
    order. An empty complete roster proves absence; unmatched callers do not.
    """
    out = {}
    claimed = set()
    candidates = {}
    for key, uris, names in targets:
        scores = [_match_score(p, uris, names) for p in participants]
        best = max(scores, default=0)
        candidates[key] = {i for i, score in enumerate(scores) if score == best and best}
    for key, _uris, _names in targets:
        found = candidates[key]
        if len(found) != 1:
            continue
        index = next(iter(found))
        if sum(index in values for values in candidates.values()) != 1:
            continue
        claimed.add(index)
        out[key] = (_state_of(participants[index]["status"]),
                    "matched by unique SIP URI, alias or name", "identity")
    spare = [p for i, p in enumerate(participants) if i not in claimed]
    for key, _uris, _names in targets:
        if key in out:
            continue
        if not spare and not candidates[key]:
            out[key] = (ABSENT, "the complete live roster has no SIP/H.323 "
                                "caller that could be this room", None)
        else:
            out[key] = (UNKNOWN, UNIDENTIFIED, None)
    return out


def _state_of(status):
    return {"in_waiting_room": WAITING_ROOM, "in_meeting": IN_CLASS}.get(
        status, UNKNOWN)


# -- the thread ---------------------------------------------------------

@dataclass
class _LegFarEnd:
    state: str = None
    detail: str = None
    # When the current state was first seen, for the alert's grace.
    since: datetime = None
    checked_at: datetime = None
    checked_mono: float = None
    since_mono: float = None
    # The titles alerted for this leg in this class.
    alerted: set = None
    # The room's alert scope (None for an external site) and its class.
    device_name: str = None
    occurrence_id: int = None
    label: str = None


class _Halted(Exception):
    """Zoom asked us to back off; no more calls until the backoff ends."""


class FarEndMonitor(PeriodicThread):
    """The thread, plus `tick()` for tests to drive with a fake clock.
    `config` is read on every tick, so a reload applies at the next one."""

    label = "Zoom far-end check"

    def __init__(self, orchestrator, config, alerter, log_fn,
                 client_factory=None, now_fn=now_utc, monotonic_fn=time.monotonic):
        super().__init__("SentinelFarEnd",
                         lambda: self.settings.poll_interval_sec)
        self.orch = orchestrator
        self.config = config
        self.alerter = alerter
        self.log = log_fn
        self.client_factory = client_factory or FarEndZoomClient.from_config
        self.now = now_fn
        self.monotonic = monotonic_fn
        self._connected_since = {}
        self._client = None
        self._client_creds = None
        self._membership = {}            # meeting id -> (bool, checked at)
        self._legs = {}                  # (session id, leg name) -> _LegFarEnd
        self._backoff_until = None
        self._last_error = None
        self._last_tick_at = None
        self._logged_unmatched = set()   # session ids
        self._seen_live = set()          # leg keys with a live meeting observation
        self._lock = threading.RLock()   # guards evidence publication and invalidation
        self._tick_lock = threading.Lock()
        self._evidence_generation = 0
        self._cache_generation = 0

    @property
    def settings(self):
        return self.config.far_end

    def start_note(self):
        return ("" if self.config.zoom.configured()
                else f" ({NOT_CONFIGURED}; no Zoom calls)")

    # -- what the board and the dashboard read ---------------------------

    def invalidate_evidence(self):
        """Retire old evidence on reload, including an admitted slow tick.

        Do not wait for Zoom I/O. Publication and warning resolution share a
        lock so a late response cannot recreate a retired badge or alert.
        Tick-owned caches are reset by the next pass under its own lock.
        """
        with self._lock:
            self._evidence_generation += 1
            entries, self._legs = self._legs, {}
            self._last_error = None
            for key, entry in entries.items():
                self._resolve(key, entry, "Zoom evidence monitoring was disabled or reconfigured")

    def findings(self, session_id, leg_name):
        """The leg's far-end state as badge dicts (title, detail,
        severity, state); [] when there is nothing to say."""
        with self._lock:
            if not self.settings.enabled:
                return []
            entry = self._legs.get((session_id, leg_name))
            if entry is None or entry.state is None:
                return []
            if entry.state == IN_CLASS:
                return [{"title": IN_CLASS_TITLE, "detail": entry.detail,
                         "severity": SEV_INFO, "state": IN_CLASS}]
            if entry.state in INFO_TITLES:
                return [{"title": INFO_TITLES[entry.state], "detail": entry.detail,
                         "severity": SEV_INFO, "state": entry.state}]
            return [{"title": TITLES[entry.state], "detail": entry.detail,
                     "severity": SEV_WARNING, "state": entry.state}]

    def room_findings(self):
        """{room: [warning finding, ...]} for the dashboard's alert cards;
        in_class is left to the board."""
        out = {}
        with self._lock:
            keys = list(self._legs)
        for session_id, name in keys:
            found = [f for f in self.findings(session_id, name)
                     if f["severity"] == SEV_WARNING]
            if found:
                out.setdefault(name, []).extend(found)
        return out

    def status(self):
        return {
            "enabled": self.settings.enabled,
            "zoom_configured": self.config.zoom.configured(),
            "running": self.is_alive(),
            "last_tick_at": (self._last_tick_at.isoformat()
                             if self._last_tick_at else None),
            "last_error": self._last_error,
            "legs_watched": len(self._legs),
        }

    # -- the tick ---------------------------------------------------------

    def _client_for_tick(self):
        zoom = self.config.zoom
        if not zoom.configured():
            self._client = None
            self._client_creds = None
            self._backoff_until = None
            return None
        creds = (zoom.account_id, zoom.client_id, zoom.client_secret)
        if creds != self._client_creds:
            self._client = self.client_factory(zoom)
            self._client_creds = creds
            self._membership.clear()
            self._backoff_until = None
        return self._client

    def tick(self, now=None):
        """One pass over every connected Zoom-bound leg."""
        with self._tick_lock:
            with self._lock:
                if not self.settings.enabled:
                    self.invalidate_evidence()
                    return
                generation = self._evidence_generation
            if self._cache_generation != generation:
                self._membership.clear()
                self._connected_since.clear()
                self._seen_live.clear()
                self._logged_unmatched.clear()
                self._cache_generation = generation
            now = (now or self.now()).astimezone(timezone.utc).replace(microsecond=0)
            client = self._client_for_tick()
            targets = self._zoom_legs()
            self._forget_gone(targets)
            # Every leg in a meeting is matched together, so one just
            # connected still counts when telling rooms apart; only the
            # legs that are due are settled.
            by_meeting = {}
            for key, info in targets.items():
                by_meeting.setdefault(info["meeting_id"], []).append(
                    (key, info))
            for meeting_id, legs in by_meeting.items():
                due = [(k, i) for k, i in legs if self._due(k, i, now)]
                if not due:
                    continue
                try:
                    results = self._check_meeting(client, meeting_id, legs,
                                                  now)
                except _Halted:
                    # A scoped wait clears stale evidence but does not stop
                    # later meetings from making useful ownership reads.
                    results = {key: (UNKNOWN, "Zoom evidence delayed by a quota wait", None)
                               for key, _info in due}
                except ZoomError as e:
                    self._record_error(e)
                    state = (UNAUTHORIZED if e.status in (401, 403)
                             or e.code == 4711 else UNKNOWN)
                    results = {key: (state, "Zoom evidence unavailable: " + str(e), None)
                               for key, _info in due}
                else:
                    self._last_error = None
                for key, info in due:
                    state, detail, _how = results.get(
                        key, (UNKNOWN, UNIDENTIFIED, None))
                    with self._lock:
                        if generation != self._evidence_generation or not self.settings.enabled:
                            return
                        self._settle(key, info, state, detail, now)
            self._last_tick_at = now

    def _zoom_legs(self):
        """{(session id, leg name): info} for every connected leg dialled
        into a Zoom CRC address, in a live session not closing."""
        out = {}
        for session in self.orch.sessions():
            if getattr(session, "transport", None) == "room_pair":
                continue
            if session.closing or session.state not in LIVE_SESSION_STATES:
                continue
            for leg in list(session.legs):
                if leg.state != LEG_CONNECTED or leg.dropped_by_operator:
                    continue
                info = self._leg_info(session, leg)
                if info is not None:
                    out[(session.id, leg.device_name)] = info
        return out

    def _leg_info(self, session, leg):
        """The meeting a leg dialled and how to recognise it there, or None
        when the leg is not Zoom-bound."""
        if leg.is_external_leg:
            dialled = leg.external_destination
            # Pexip is the caller: it presents the conference's alias.
            uris = _hint_uris([session.destination])
            names = {_clean_name(leg.device_name),
                     _clean_name(session.conference)}
            device_name = None
        elif session.is_external:
            dialled = session.destination
            runtime = getattr(session, "runtime", None)
            config = runtime.config if runtime is not None else self.config
            dev = next((d for d in config.devices
                        if d.name == leg.device_name), None)
            uris = _hint_uris([dev.sip_uri] if dev and dev.sip_uri else [])
            names = {_clean_name(leg.device_name)}
            device_name = leg.device_name
        else:
            return None
        try:
            meeting_id = parse_zoom_crc(dialled or "")["meeting_id"]
        except DestinationError:
            return None
        return {"meeting_id": meeting_id, "uris": uris,
                "names": {n for n in names if n},
                "connected_at": leg.connected_at,
                "device_name": device_name,
                "occurrence_id": session.occurrence_id,
                "label": session.label}

    def _due(self, key, info, now):
        settings = self.settings
        mono = self.monotonic()
        observed = info["connected_at"]
        previous = self._connected_since.get(key)
        if previous is None or previous[0] != observed:
            if previous is not None:
                with self._lock:
                    retired = self._legs.pop(key, None)
                if retired is not None:
                    self._resolve(key, retired, "the room reconnected")
            connected = parse_observed_utc(observed)
            elapsed = max(0.0, (now - connected).total_seconds()) if connected else 0.0
            previous = self._connected_since[key] = (observed, mono - elapsed)
        if mono - previous[1] < settings.first_check_sec:
            return False
        with self._lock:
            entry = self._legs.get(key)
        if entry is None or entry.checked_mono is None:
            return True
        # A little slack so a tick a second early is not skipped.
        return mono - entry.checked_mono >= settings.poll_interval_sec - 5

    def _check_meeting(self, client, meeting_id, legs, now):
        if client is None:
            return {key: (UNKNOWN, NOT_CONFIGURED, None) for key, _i in legs}
        if not self._on_account(client, meeting_id, now):
            return {key: (ACCOUNT_EXTERNAL, NOT_ON_ACCOUNT, None) for key, _i in legs}
        if not self._call(client.meeting_live, meeting_id, now=now):
            detail = ("Zoom does not show a live meeting; this can be a host "
                      "lobby or a meeting that ended. Host state is not observed.")
            return {key: (NOT_LIVE if key in self._seen_live else NOT_STARTED,
                          detail, None) for key, _i in legs}
        self._seen_live.update(key for key, _i in legs)
        try:
            participants = self._call(client.live_sip_participants, meeting_id,
                                      now=now)
        except ZoomNotLive as exc:
            return {key: (NOT_LIVE, str(exc), None) for key, _i in legs}
        results = match_legs(
            [(key, info["uris"], info["names"]) for key, info in legs],
            participants)
        self._log_unmatched(meeting_id, legs, results, participants)
        return results

    def _on_account(self, client, meeting_id, now):
        known = self._membership.get(meeting_id)
        if known and now - known[1] < (MEMBERSHIP_TTL if known[0]
                                       else NOT_OURS_TTL):
            return known[0]
        try:
            self._call(client.on_account, meeting_id, now=now)
        except ZoomNotFound:
            self._membership[meeting_id] = (False, now)
            return False
        self._membership[meeting_id] = (True, now)
        return True

    def _call(self, fn, *args, now):
        if self._backoff_until is not None and now < self._backoff_until:
            raise _Halted()
        try:
            return fn(*args)
        except ZoomRateLimited as e:
            if e.quota is None:  # compatibility for a custom client
                self._backoff_until = now + timedelta(seconds=e.retry_after_sec)
            self.log(f"Zoom far-end check: Zoom rate limit; quota waits for "
                     f"{e.retry_after_sec}s.")
            raise _Halted() from e

    def _record_error(self, error):
        message = str(error)
        if message != self._last_error:
            self.log(f"Zoom far-end check: {message}")
        self._last_error = message

    def _log_unmatched(self, meeting_id, legs, results, participants):
        """Once per class, how Zoom presents the SIP/H.323 callers when a
        room could not be matched by URI or name: the live test's evidence
        for the matching rule. Callers are room systems, not people."""
        unidentified = [key for key, _i in legs
                        if results.get(key, (None, None, None))[2]
                        != "identity"]
        if not unidentified or not participants:
            return
        sessions = {key[0] for key in unidentified}
        if sessions <= self._logged_unmatched:
            return
        self._logged_unmatched |= sessions
        shown = "; ".join(
            f"status={p['status']} uris={sorted(p['uris']) or '-'} "
            f"name={p['name'] or '-'}" for p in participants) or "none"
        self.log(f"Zoom far-end check: meeting {meeting_id}: no room matched "
                 f"by URI or name; SIP/H.323 callers: {shown}")

    # -- state and alerts ---------------------------------------------------

    def _settle(self, key, info, state, detail, now):
        with self._lock:
            entry = self._legs.get(key)
            if entry is None:
                entry = self._legs[key] = _LegFarEnd(alerted=set())
            entry.device_name = info["device_name"]
            entry.occurrence_id = info["occurrence_id"]
            entry.label = info["label"]
            changed = entry.state != state
            if changed:
                entry.since = now
                entry.since_mono = self.monotonic()
            previous = entry.state
            entry.state, entry.detail, entry.checked_at = state, detail, now
            entry.checked_mono = self.monotonic()
        name = key[1]
        if changed:
            self.log(f"Session {key[0]}: {name} far end "
                     f"{previous or 'unchecked'} -> {state} ({detail})")
            self.orch._record(name, "zoom_far_end",
                              f"session={key[0]} {state}: {detail}")
        if state == IN_CLASS or state in INFO_TITLES:
            self._resolve(key, entry, "the room is in class" if state == IN_CLASS
                          else "Zoom no longer provides evidence for that warning")
            return
        if state not in TITLES:
            return
        self._maybe_alert(key, entry, now)

    def _maybe_alert(self, key, entry, now):
        minutes = self.settings.alert_after_min
        title = TITLES[entry.state]
        if minutes <= 0 or title in entry.alerted:
            return
        if self.monotonic() - entry.since_mono < minutes * 60:
            return
        entry.alerted.add(title)
        if self.alerter is None:
            return
        self.alerter.notify(
            title,
            f"{key[1]} reads connected to {entry.label}, but "
            f"{_WHAT[entry.state]} for {minutes}+ min ({entry.detail}). "
            f"{_ADVICE[entry.state]}",
            severity=SEV_WARNING, device_name=entry.device_name,
            occurrence_id=entry.occurrence_id)

    def _resolve(self, key, entry, why):
        titles = tuple(entry.alerted)
        entry.alerted.clear()
        if not titles or self.alerter is None or entry.device_name is None:
            return
        self.alerter.resolve_titled(entry.device_name, titles,
                                    occurrence_id=entry.occurrence_id,
                                    why=why)

    def _forget_gone(self, targets):
        """Legs no longer connected, or whose class ended: resolve their
        alerts and forget them."""
        self._connected_since = {key: value for key, value in self._connected_since.items()
                                 if key in targets}
        with self._lock:
            gone = [(k, e) for k, e in self._legs.items() if k not in targets]
            for key, _entry in gone:
                self._legs.pop(key, None)
        for key, entry in gone:
            self._resolve(key, entry, "the leg is no longer connected or "
                                      "the class ended")
        live_sessions = {k[0] for k in targets}
        self._logged_unmatched &= live_sessions
        self._seen_live.intersection_update(targets)


_WHAT = {
    WAITING_ROOM: "Zoom has it in the waiting room",
    NOT_STARTED: "the meeting has not been observed live",
    ABSENT: "Zoom does not list it in the meeting",
}
_ADVICE = {
    WAITING_ROOM: "Ask the host to admit the room, or turn the waiting "
                  "room off for this meeting.",
    NOT_STARTED: "Zoom has no live meeting. It may not have started or may have ended. Check the teacher "
                 "is on, and that the meeting ID is the one they started.",
    ABSENT: "Check the dial string and passcode on the class's external "
            "destination; the room may be in a different meeting.",
}
