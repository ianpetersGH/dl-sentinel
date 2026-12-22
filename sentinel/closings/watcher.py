"""ClosingsWatcher: the shadow-mode school-closings watcher (#535).

One pass: fetch every due source (one at a time, spaced per host, no lock
held), parse, write the fetches and sighting changes in one transaction,
fold the open sightings into a verdict per district and school date, and
raise info alerts for what changed. It never writes district_closures,
exception_days, cancellations, occurrences or series, and has no auto mode.

A pass that raises is logged by PeriodicThread and the next one runs on
time; nothing here reaches the poller, scheduler or orchestrator.
"""

import socket
import ssl
import threading
import time
from datetime import datetime, timedelta
from urllib.error import HTTPError, URLError

from .. import closures, http
from ..constants import SEV_INFO
from ..periodic import PeriodicThread
from ..timeutil import get_zone, now_utc, store_utc
from . import decide, names, parse
from .sources import (BY_ID, TV_LISTING_EXPECTED, HOST_SPACING_SEC, KIND_CONFIRM,
                      KIND_DECISION, PARENTSQUARE, SOURCES, USER_AGENT)

TICK_SEC = 30
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
# When set, every watcher built without its own transport uses this. The
# test helpers set it to one that refuses, so no test reaches the internet.
TRANSPORT_OVERRIDE = None


def _default_transport(*args, **kwargs):
    if TRANSPORT_OVERRIDE is not None:
        return TRANSPORT_OVERRIDE(*args, **kwargs)
    return http.call(*args, **kwargs)

MORNING_START = "05:00"
MORNING_END = "08:15"
HEALTH_FAILURES = 3
NOTHING_CHANGED = "Nothing was changed."

TITLE_PREFIX = "Closings (shadow): "
TITLE_DECISION = TITLE_PREFIX + "{district} {words} {day}"
TITLE_REVIEW = TITLE_PREFIX + "{district} notice needs review {day}"
TITLE_GONE = TITLE_PREFIX + "{district} notice removed from {source}"
TITLE_SITE = TITLE_PREFIX + "{district} site popup {day}"
TITLE_HEALTH = TITLE_PREFIX + "{source} failing"
TITLE_UNPARSED = (TITLE_PREFIX + "{source} is showing closings Sentinel "
                  "could not read")
TITLE_DIRECTORY = TITLE_PREFIX + "{source} directory is missing names"


def error_class(exc):
    """dns | tls | timeout | connect | http_<status> | too_large | other, so a firewall
    or web-filter block can be told from a feed outage."""
    if isinstance(exc, HTTPError):
        return f"http_{exc.code}"
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, http.ResponseTooLarge):
        return "too_large"
    if isinstance(reason, socket.gaierror):
        return "dns"
    if isinstance(reason, (ssl.SSLError, ssl.CertificateError)):
        return "tls"
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(reason, (ConnectionError, OSError)):
        return "connect"
    return "other"


def _day_label(date_str):
    d = datetime.strptime(date_str, "%Y-%m-%d")
    return f"{d.strftime('%a')} {d.month}/{d.day}"


class ClosingsWatcher(PeriodicThread):
    label = "Closings watcher (shadow)"

    def __init__(self, store, config, alerter, log_fn, db, *,
                 transport=None, sleep=None, clock=None):
        super().__init__("closings-watcher", TICK_SEC)
        self.store = store
        self.config = config
        self.alerter = alerter
        self.log = log_fn
        self.db = db
        # Tests pass fakes; the service uses the shared HTTP helper.
        self.transport = transport or _default_transport
        self._sleep = sleep or self._default_sleep
        self._clock = clock or now_utc
        self._pass_lock = threading.Lock()
        self._last_attempt = {}       # source id -> aware UTC
        self._host_last = {}          # host -> monotonic
        self.last_pass_at = None
        self.last_pass_summary = None

    def _default_sleep(self, seconds):
        # Inside the thread a stop ends the wait; fetch_now runs in a
        # request thread, where the stop event may already be set.
        if self.is_alive() and threading.current_thread() is self._thread:
            self._stop_event.wait(seconds)
        else:
            time.sleep(seconds)

    def start_note(self):
        return f" (mode {self.config.closings.mode}, {len(SOURCES)} sources)"

    # -- cadence -----------------------------------------------------------

    @property
    def tz(self):
        return get_zone(self.config.timezone)

    def is_school_day(self, d):
        if d.weekday() >= 5:
            return False
        return d.isoformat() not in self._exception_days()

    def _exception_days(self):
        try:
            return set(self.db.schedule.get_exception_days())
        except Exception:
            return set()

    def in_morning_window(self, now_local):
        hhmm = now_local.strftime("%H:%M")
        return (MORNING_START <= hhmm < MORNING_END
                and self.is_school_day(now_local.date()))

    def interval_for(self, source, now_local, morning=None):
        c = self.config.closings
        if source.cadence == PARENTSQUARE:
            return c.parentsquare_interval_sec
        if morning is None:
            morning = self.in_morning_window(now_local)
        if morning and source.parser != "nws":
            return c.morning_interval_sec
        return c.poll_interval_sec

    def due_sources(self, now):
        if not self._last_attempt:
            self._seed_attempts()
        now_local = now.astimezone(self.tz)
        # One exception-day read per tick, not one per source.
        morning = self.in_morning_window(now_local)
        due = []
        for s in SOURCES:
            last = self._last_attempt.get(s.id)
            if last is None or (now - last).total_seconds() >= \
                    self.interval_for(s, now_local, morning) - 5:
                due.append(s)
        return due

    def _seed_attempts(self):
        """After a restart, carry on from the last stored fetch instead of
        fetching everything at once."""
        for s in SOURCES:
            recent = self.store.recent_fetches(s.id, limit=1)
            if recent:
                self._last_attempt[s.id] = datetime.fromisoformat(
                    recent[0]["fetched_at_utc"])

    def next_pass_at(self):
        now = self._clock()
        now_local = now.astimezone(self.tz)
        morning = self.in_morning_window(now_local)
        times = []
        for s in SOURCES:
            last = self._last_attempt.get(s.id)
            times.append(now if last is None else
                         last + timedelta(seconds=self.interval_for(
                             s, now_local, morning)))
        return store_utc(max(min(times), now)) if times else None

    # -- the pass ------------------------------------------------------------

    def tick(self):
        if self.config.closings.mode != "shadow":
            return
        due = self.due_sources(self._clock())
        if due:
            self.run_pass(due)

    def fetch_now(self):
        """One pass over every source, now, in the caller's thread. Waits
        for a running pass rather than overlapping it."""
        if self.config.closings.mode != "shadow":
            return None
        return self.run_pass(list(SOURCES))

    def run_pass(self, sources):
        with self._pass_lock:
            results = [self._fetch(s) for s in sources]
            now = self._clock()
            now_iso = store_utc(now)
            tz = self.tz
            lookup = names.build_lookup(self.config.closings.names)
            districts = closures.closable_districts(
            self.config.devices, self.config.fleet_policy.closure_excluded_schools)
            harmless = self.config.closings.harmless_qualifiers
            exceptions = self._exception_days()

            def school_day(d):
                return d.weekday() < 5 and d.isoformat() not in exceptions

            def fields(source_id, entry, first_seen):
                return decide.sighting_fields(
                    source_id, entry, first_seen, tz=tz, lookup=lookup,
                    districts=districts, is_school_day=school_day,
                    harmless=harmless)

            changes = self.store.record_pass(results, now_iso, fields)
            decided = self._decide(now)
            self._alert(results, changes, decided, now)
            self.last_pass_at = now_iso
            states = [r["parse_state"] for r in results]
            self.last_pass_summary = {
                "sources": len(results),
                "ok": sum(s.startswith("ok_") for s in states),
                "failed": len(states) - sum(s.startswith("ok_")
                                            for s in states),
                "new_sightings": len(changes["new"]),
                "gone_sightings": len(changes["gone"]),
                "decisions_changed": len(decided)}
            self.db.record_heartbeat("closings",
                                     detail=str(self.last_pass_summary))
            return self.last_pass_summary

    def _space(self, host):
        last = self._host_last.get(host)
        if last is not None:
            wait = HOST_SPACING_SEC - (time.monotonic() - last)
            if wait > 0:
                self._sleep(wait)
        self._host_last[host] = time.monotonic()

    def _fetch(self, source):
        """One request -> a result dict. Never raises."""
        from urllib.parse import urlparse
        started = self._clock()
        self._last_attempt[source.id] = started
        self._space(urlparse(source.url).hostname)
        out = {"source": source.id, "url": source.url,
               "fetched_at_utc": store_utc(started), "entries": [],
               "body": None, "headers": None, "http_status": None,
               "error_class": None, "error": None}
        t0 = time.monotonic()
        try:
            status, headers, body = self.transport(
                "GET", source.url,
                headers={"User-Agent": USER_AGENT,
                         "Accept": "application/json, text/html;q=0.9, */*"},
                timeout=self.config.closings.request_timeout_sec,
                verify=True, max_bytes=MAX_RESPONSE_BYTES)
            out["http_status"] = status
            out["headers"] = {k.lower(): v for k, v in dict(
                headers or {}).items()}
            out["body"] = body
        except Exception as e:
            out["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
            out["error_class"] = error_class(e)
            out["http_status"] = getattr(e, "code", None)
            out["error"] = f"{type(e).__name__}: {e}"[:500]
            out["parse_state"] = parse.FETCH_ERROR
            return out
        out["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        try:
            parsed = parse.PARSERS[source.parser](body)
            out["parse_state"], out["entries"] = parsed[0], parsed[1]
            if source.parser == "tv_listing":
                out["directory"] = parsed[2]
        except parse.ParseError as e:
            out["parse_state"] = parse.PARSE_ERROR
            out["error_class"] = "parse"
            out["error"] = str(e)[:500]
        except Exception as e:
            out["parse_state"] = parse.PARSE_ERROR
            out["error_class"] = "parse"
            out["error"] = f"{type(e).__name__}: {e}"[:500]
        return out

    # -- decisions -------------------------------------------------------------

    def _decide(self, now):
        """Write a decision row for each (district, date) whose verdict
        changed. Returns the new decisions."""
        c = self.config.closings
        now_local = now.astimezone(self.tz)
        today = now_local.date().isoformat()
        opens = [s for s in self.store.open_matched_sightings(today)
                 if s["match_kind"] == "exact"
                 and BY_ID.get(s["source"]) is not None
                 and BY_ID[s["source"]].kind == KIND_DECISION]
        folded = decide.fold(opens, c.delay_base_time)
        current = {(d["district"], d["date"]): d
                   for d in self.store.current_decisions(today)}
        schools = closures.school_map(self.config.devices)
        written = []
        for key in sorted(set(folded) | set(current)):
            district, date = key
            want = folded.get(key)
            have = current.get(key)
            if want is None:
                if have is None or have["verdict"] == parse.WITHDRAWN:
                    continue
                want = {"verdict": parse.WITHDRAWN, "until_time": None,
                        "sighting_ids": []}
            elif have is not None and have["verdict"] == want["verdict"] \
                    and have["until_time"] == want["until_time"]:
                continue
            imp = None
            if want["verdict"] in (parse.WOULD_CLOSE, parse.WOULD_DELAY,
                                   parse.WOULD_DISMISS_EARLY):
                rows = decide.schedule_rows(self.db, date)
                closed = self.db.schedule.closures_by_date(date).get(date, {})
                imp = decide.impact(rows, district, want["verdict"],
                                    want["until_time"], schools, closed)
            row = {"district": district, "date": date, **want,
                   "before_deadline": decide.before_deadline(
                       now_local, date, c.decision_deadline),
                   "impact": imp}
            row["id"] = self.store.write_decision(row, store_utc(now))
            row["previous"] = have
            written.append(row)
        return written

    # -- alerts ----------------------------------------------------------------

    def _notify(self, key, title, message, now_iso):
        if self.store.claim_alert(key, now_iso):
            self.alerter.notify(title, message, severity=SEV_INFO)

    def _alert(self, results, changes, decided, now):
        now_iso = store_utc(now)
        now_local = now.astimezone(self.tz)
        today = now_local.date().isoformat()
        sightings = {s["id"]: s for s in changes["new"]}
        alerted = set()
        for d in decided:
            alerted.add((d["district"], d["date"]))
            self._notify(f"decision:{d['id']}", TITLE_DECISION.format(
                district=d["district"],
                words=decide.VERDICT_WORDS.get(d["verdict"], d["verdict"]),
                day=_day_label(d["date"])),
                self._decision_message(d, sightings), now_iso)
        for s in changes["new"]:
            source = BY_ID.get(s["source"])
            if source is None:
                continue
            if source.kind == KIND_CONFIRM and s.get("status") != parse.OTHER:
                self._notify(f"site:{s['id']}", TITLE_SITE.format(
                    district=s["district"], day=_day_label(s["applies_date"])),
                    f"{source.label}: \"{s['raw_name']}\" - "
                    f"{s['raw_status'][:300]}. Confirmation only. "
                    + NOTHING_CHANGED, now_iso)
            if s["match_kind"] == "exact" and s["verdict"] == parse.REVIEW \
                    and not any((d, s["applies_date"]) in alerted
                                for d in decide.split_districts(
                                    s["district"])):
                self._notify(f"review:{s['id']}", TITLE_REVIEW.format(
                    district=s["district"], day=_day_label(s["applies_date"])),
                    self._sighting_text(s) + " " + NOTHING_CHANGED, now_iso)
        for s in changes["gone"]:
            if s["match_kind"] == "exact" and s["verdict"] != parse.IGNORE \
                    and (s["applies_date"] or "") >= today:
                source = BY_ID.get(s["source"])
                self._notify(f"gone:{s['id']}", TITLE_GONE.format(
                    district=s["district"],
                    source=source.label if source else s["source"]),
                    f"\"{s['raw_name']}: {s['raw_status']}\" (for "
                    f"{s['applies_date']}) was listed from "
                    f"{self._local_hm(s['first_seen_utc'])} and is gone as of "
                    f"{self._local_hm(s['gone_at_utc'])}. "
                    + NOTHING_CHANGED, now_iso)
        morning = self.in_morning_window(now_local)
        for r in results:
            source = BY_ID[r["source"]]
            if r["parse_state"] == parse.UNPARSED_ACTIVE:
                self._notify(f"unparsed:{source.id}:{today}",
                             TITLE_UNPARSED.format(source=source.label),
                             f"{source.label} no longer says there are no "
                             "closings, and Sentinel could not read any "
                             f"entry. Check {source.url} by hand. The raw "
                             "page is stored (get_closings_fetch).", now_iso)
            # Only a fully quiet page lists the directory; a storm-day quiet
            # page lists none (None), which is not "every name missing".
            if r.get("directory") is not None and \
                    r["parse_state"] == parse.OK_EMPTY:
                missing = self.directory_missing(source, r["directory"])
                if missing:
                    self._notify(
                        f"directory:{source.id}:{today}",
                        TITLE_DIRECTORY.format(source=source.label),
                        f"{source.label} no longer lists: "
                        f"{', '.join(missing)}. A renamed entry would be "
                        "missed by the exact-name match.", now_iso)
            if morning and r["parse_state"] in (parse.FETCH_ERROR,
                                                parse.PARSE_ERROR):
                health = self.store.source_health(source.id)
                if health["consecutive_failures"] >= HEALTH_FAILURES:
                    self._notify(
                        f"health:{source.id}:{today}",
                        TITLE_HEALTH.format(source=source.label),
                        f"{health['consecutive_failures']} failed fetches in "
                        f"a row; last: {r['error_class']} {r['error']}. "
                        "DNS, TLS or connect errors usually mean the web "
                        "filter or firewall is blocking the host.", now_iso)

    @staticmethod
    def directory_missing(source, directory):
        listed = {names.normalize(n) for n in directory}
        return [n for n in TV_LISTING_EXPECTED.get(source.county, [])
                if names.normalize(n) not in listed]

    def _local_hm(self, iso):
        if not iso:
            return "?"
        return datetime.fromisoformat(iso).astimezone(self.tz).strftime(
            "%a %H:%M")

    def _sighting_text(self, s):
        source = BY_ID.get(s["source"])
        return (f"{source.label if source else s['source']}: "
                f"\"{s['raw_name']}: {s['raw_status']}\", first seen "
                f"{self._local_hm(s['first_seen_utc'])}; read as "
                f"{s['status']} for {s['applies_date']} ({s['date_basis']}); "
                f"{s['verdict']}: {s['verdict_reason']}.")

    def _decision_message(self, d, new_sightings):
        parts = []
        if d["verdict"] == parse.WITHDRAWN:
            prev = d.get("previous") or {}
            parts.append(f"The listing behind \"{decide.VERDICT_WORDS.get(prev.get('verdict'), prev.get('verdict'))}\" "
                         "is gone from every source.")
        for sid in d["sighting_ids"]:
            s = new_sightings.get(sid) or self._sighting(sid)
            if s:
                parts.append(self._sighting_text(s))
        if d.get("until_time"):
            parts.append(f"Read as until {d['until_time']}.")
        prev = d.get("previous")
        if prev and d["verdict"] != parse.WITHDRAWN:
            parts.append(f"Was: {decide.VERDICT_WORDS.get(prev['verdict'], prev['verdict'])}"
                         + (f" until {prev['until_time']}"
                            if prev.get("until_time") else "") + ".")
        parts.append("Before the {} deadline.".format(
            self.config.closings.decision_deadline) if d["before_deadline"]
            else "After the {} deadline.".format(
                self.config.closings.decision_deadline))
        lines = decide.impact_lines(d.get("impact") or {})
        if d.get("impact") is not None:
            parts.append("Impact: " + ("; ".join(lines) if lines
                                       else "no class affected."))
        parts.append(NOTHING_CHANGED)
        enter = decide.to_enter(d["district"], d["date"], d["verdict"],
                                d.get("until_time"))
        if enter:
            parts.append(enter)
        return " ".join(parts)

    def _sighting(self, sid):
        rows = self.store._rows("SELECT * FROM closing_sightings WHERE id = ?",
                                (sid,))
        return rows[0] if rows else None
