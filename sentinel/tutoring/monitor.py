"""The tutoring monitor thread and the per-session state machine.

Each tick walks the sessions not yet final and sets each one's state:

    scheduled ─► waiting ─► live ─► completed | late_start      (from the report)
                   │                    ▲
                   └──► not_started ────┘  (a late meeting can still arrive)
    unknown      Zoom not configured, meeting not on our account, or Zoom
                 could not be read: never a verdict

`waiting` covers the lead window and the first `late_start_grace_min`, and
a meeting already open before the start. `late_start` started more than the
grace late. Until the scheduled end the Dashboard API gives live state;
after `report_delay_min` the Report API gives the durable record, retried
until `report_cutoff_min`, when the session is finalised and never polled
again.

Tutors reuse one meeting ID across sessions, so instances match sessions by
time overlap and join/leave segments are clipped to each session's window.
With the `zoom` block incomplete no HTTP request is made, and sessions are
left unfinalised so later credentials can fill them in.
"""

import threading
from datetime import datetime, timedelta

from ..periodic import PeriodicThread
from ..timeutil import get_zone, now_utc, parse_stored_utc, store_utc
from ..zoom import ZoomError, ZoomNotFound, ZoomRateLimited
from .states import (STATE_COMPLETED, STATE_LATE_START, STATE_LIVE,
                     STATE_NOT_STARTED, STATE_SCHEDULED, STATE_UNKNOWN,
                     STATE_WAITING)
from .zoom import ParticipantKeys, TutoringZoomClient

NOT_CONFIGURED = "Zoom API not configured"
NOT_ON_ACCOUNT = "Meeting is not on our Zoom account"
ALREADY_OPEN = "Meeting already open"
AWAITING_REPORT = "Waiting for Zoom's report"
NO_LIVE_MEETING = "No live meeting yet"

# How far back a tick looks for sessions that are not final.
LOOKBACK_DAYS = 7
# An instance that started this long before a session is not a candidate
# for it: a personal meeting ID's instance list goes back months.
INSTANCE_LOOKBACK = timedelta(hours=12)
# How long "on our account" is believed; "not ours" is re-checked sooner.
MEMBERSHIP_TTL = timedelta(hours=6)
NOT_OURS_TTL = timedelta(minutes=30)


class _Halted(Exception):
    """Zoom asked us to back off; no more calls until the backoff ends."""


def clip_segments(segments, start, end, default_leave=None):
    """[(key, joined, left)] -> the parts inside [start, end). An open
    segment (`left` None) ends at `default_leave` if given."""
    out = []
    for key, joined, left in segments:
        if left is None:
            left = default_leave
        j = max(joined, start)
        lv = min(left, end) if left is not None else None
        if j >= end or (lv is not None and lv <= j):
            continue
        out.append((key, j, lv))
    return out


def _presence_events(segments, until):
    """[(key, joined, left)] -> [(instant, +1 | -1)], in time order.

    Each person's overlapping segments merge into one, open segments run to
    `until`, and a leave sorts before a join at the same instant.
    """
    by_key = {}
    for key, joined, left in segments:
        by_key.setdefault(key, []).append((joined, left or until))
    events = []
    for intervals in by_key.values():
        merged = []
        for joined, left in sorted(intervals):
            if merged and joined <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], left)
            else:
                merged.append([joined, left])
        for joined, left in merged:
            if left > joined:
                events.append((joined, 1))
                events.append((left, -1))
    events.sort(key=lambda e: (e[0], e[1]))
    return events


def peak_concurrent(segments, until):
    """The most distinct people in the meeting at once."""
    current = best = 0
    for _when, delta in _presence_events(segments, until):
        current += delta
        best = max(best, current)
    return best


def together_seconds(segments, until, at_least=2):
    """Whole seconds with at least `at_least` distinct people in the meeting
    at once, from segments already clipped to the session's window."""
    total = timedelta(0)
    current = 0
    since = None
    for when, delta in _presence_events(segments, until):
        if current >= at_least:
            total += when - since
        current += delta
        since = when
    return int(total.total_seconds())


class _Pass:
    """One tick's Zoom reads, cached per meeting and shared by its sessions;
    a 429 halts every further call until the backoff ends."""

    def __init__(self, monitor, client, now):
        self.monitor = monitor
        self.client = client
        self.now = now
        self._live = {}
        self._instances = {}
        self._reports = {}
        # A tick with answers and no failures clears the last error.
        self.answered = False
        self.failed = False

    def _call(self, fn, *args):
        until = self.monitor._backoff_until
        if (self.monitor._legacy_backoff and until is not None
                and self.now < until):
            raise _Halted()
        try:
            result = fn(*args)
        except ZoomRateLimited as e:
            self.monitor._rate_limited(self.now, e)
            raise _Halted() from e
        except ZoomNotFound:
            self.answered = True          # a clean "no such thing" is an answer
            raise
        except ZoomError:
            self.failed = True
            raise
        self.answered = True
        return result

    def live(self, meeting_id):
        """(summary, segments) when the meeting is live, else None."""
        if meeting_id not in self._live:
            summary = self._call(self.client.live_meeting, meeting_id)
            segments = []
            if summary is not None:
                keys = ParticipantKeys()      # this read only; dropped after
                segments = self._call(self.client.live_participants,
                                      meeting_id, keys)
                self.monitor._membership[meeting_id] = (True, self.now)
            self._live[meeting_id] = (summary, segments) if summary else None
        return self._live[meeting_id]

    def instances(self, meeting_id):
        """The meeting's ended instances; raises ZoomNotFound when Zoom has
        no such meeting on our account."""
        if meeting_id not in self._instances:
            if not self.on_account(meeting_id):
                raise ZoomNotFound(NOT_ON_ACCOUNT)
            try:
                found = self._call(self.client.past_instances, meeting_id)
            except ZoomNotFound as e:
                self._instances[meeting_id] = e
                raise
            self._instances[meeting_id] = found
        cached = self._instances[meeting_id]
        if isinstance(cached, Exception):
            raise cached
        return cached

    def on_account(self, meeting_id):
        """Only the authenticated meeting read establishes account ownership."""
        known = self.monitor._membership.get(meeting_id)
        if known and self.now - known[1] < (MEMBERSHIP_TTL if known[0]
                                            else NOT_OURS_TTL):
            return known[0]
        try:
            self._call(self.client.on_account, meeting_id)
        except ZoomNotFound:
            self.monitor._membership[meeting_id] = (False, self.now)
            return False
        self.monitor._membership[meeting_id] = (True, self.now)
        return True

    def report(self, uuid):
        if uuid not in self._reports:
            self._reports[uuid] = self._call(self.client.report_meeting, uuid)
        return self._reports[uuid]


class TutoringMonitor(PeriodicThread):
    """The thread, plus `tick()` for tests to drive with a fake clock.
    `config` is read on every tick, so a reload applies at the next one."""

    label = "Tutoring monitor"

    def __init__(self, store, config, log_fn, client_factory=None,
                 now_fn=now_utc):
        # The interval is read after every pass, so a reload applies too.
        super().__init__("SentinelTutoring",
                         lambda: self.settings.poll_interval_sec)
        self.store = store
        self.config = config
        self.log = log_fn
        self.client_factory = client_factory or TutoringZoomClient.from_config
        self.now = now_fn
        self._client = None
        self._client_creds = None
        self._membership = {}            # meeting id -> (bool, checked at)
        self._backoff_until = None
        self._legacy_backoff = False
        self._last_error = None
        self._last_error_at = None
        self._last_tick_at = None
        self._tick_lock = threading.Lock()

    @property
    def settings(self):
        return self.config.tutoring

    # -- lifecycle ------------------------------------------------------

    def start_note(self):
        return "" if self.zoom_configured() else f" ({NOT_CONFIGURED}; no Zoom calls)"

    # -- status ---------------------------------------------------------

    def zoom_configured(self):
        return self.config.zoom.configured()

    def status(self):
        """What the tab's banner and the API report about the monitor."""
        configured = self.zoom_configured()
        return {
            "zoom_configured": configured,
            "reason": None if configured else NOT_CONFIGURED,
            "enabled": self.settings.enabled,
            "running": self.is_alive(),
            "last_tick_at": (store_utc(self._last_tick_at)
                             if self._last_tick_at else None),
            "last_error": self._last_error,
            "last_error_at": self._last_error_at,
            "backoff_until": (store_utc(self._backoff_until)
                              if self._backoff_until else None),
            "poll_interval_sec": self.settings.poll_interval_sec,
            "late_start_grace_min": self.settings.late_start_grace_min,
            "early_end_grace_min": self.settings.early_end_grace_min,
            "min_together_pct": self.settings.min_together_pct,
        }

    def _client_for_tick(self):
        """The Zoom client, rebuilt when the credentials change; None when
        they are incomplete — which is what guarantees no HTTP call."""
        zoom = self.config.zoom
        if not zoom.configured():
            self._client = None
            self._client_creds = None
            self._last_error = None
            self._backoff_until = None
            return None
        creds = (zoom.account_id, zoom.client_id, zoom.client_secret)
        if creds != self._client_creds:
            self._client = self.client_factory(zoom)
            self._client_creds = creds
            self._membership.clear()
            self._backoff_until = None
        return self._client

    def _rate_limited(self, now, error):
        self._legacy_backoff = error.quota is None
        until = now + timedelta(seconds=error.retry_after_sec)
        if self._backoff_until is None or until > self._backoff_until:
            self._backoff_until = until
            self.log(f"Tutoring: Zoom rate limit; quota waits for "
                     f"{error.retry_after_sec}s.")

    def _record_error(self, error):
        message = str(error)
        if message != self._last_error:
            self.log(f"Tutoring: {message}")
        self._last_error = message
        self._last_error_at = datetime.now().isoformat(timespec="seconds")

    # -- the tick -------------------------------------------------------

    def tick(self, now=None):
        """One pass over every session that is not final."""
        with self._tick_lock:
            now = (now or self.now()).replace(microsecond=0)
            client = self._client_for_tick()
            tz = get_zone(self.config.timezone)
            since = (now.astimezone(tz).date()
                     - timedelta(days=LOOKBACK_DAYS)).isoformat()
            ctx = _Pass(self, client, now) if client is not None else None
            for row in self.store.unfinalized_since(since):
                try:
                    self._process(row, ctx, now)
                except _Halted:
                    continue
                except ZoomError as e:
                    self._record_error(e)
                    self._zoom_failed(row, e)
                except Exception as e:
                    self.log(f"Tutoring: session {row['id']} skipped: {e}")
            if ctx is not None and ctx.answered and not ctx.failed:
                self._last_error = None       # Zoom is answering again
            self._last_tick_at = now

    def _process(self, row, ctx, now):
        start = parse_stored_utc(row["starts_at_utc"])
        end = parse_stored_utc(row["ends_at_utc"])
        if start is None or end is None or end <= start:
            return
        lead = timedelta(minutes=self.settings.lead_minutes)
        if now < start - lead:
            self._write(row, state=STATE_SCHEDULED, state_detail=None)
            return
        if ctx is None:
            # No credentials: no verdict and no call; left unfinalised.
            self._write(row, state=STATE_UNKNOWN, state_detail=NOT_CONFIGURED,
                        participants_now=None)
            return
        if now < end:
            self._live_phase(row, ctx, now, start, end)
        else:
            self._after_phase(row, ctx, now, start, end)

    # -- live -----------------------------------------------------------

    def _live_phase(self, row, ctx, now, start, end):
        meeting_id = row["meeting_id"]
        if ctx.on_account(meeting_id) is False:
            # Out of reach, not a failure; re-checked after NOT_OURS_TTL.
            self._write(row, state=STATE_UNKNOWN, state_detail=NOT_ON_ACCOUNT,
                        participants_now=None, last_polled_at=store_utc(now))
            return
        live = ctx.live(meeting_id)
        grace = timedelta(minutes=self.settings.late_start_grace_min)
        if live is not None and live[0]["start"] < end:
            summary, segments = live
            in_now = len({key for key, _j, left in segments if left is None})
            if now < start:
                # Open before the bell: likely the previous session's.
                self._write(row, state=STATE_WAITING, state_detail=ALREADY_OPEN,
                            participants_now=in_now, last_polled_at=store_utc(now))
                return
            first = parse_stored_utc(row["actual_start_utc"])
            began = min(first, summary["start"]) if first else summary["start"]
            clipped = clip_segments(segments, start, end)
            peak = max(row["peak_participants"] or 0, in_now,
                       peak_concurrent(clipped, min(now, end)))
            distinct = max(row["distinct_participants"] or 0,
                           len({key for key, _j, _l in clipped}))
            # Never lowered; a restarted meeting under-counts until the
            # report, since one read's keys cannot span two instances.
            together = max(row["together_sec"] or 0,
                           together_seconds(clipped, min(now, end)))
            # Replace only this instance's part of the segments.
            self.store.replace_segments(
                row["id"], [(j, lv) for _k, j, lv in clipped],
                from_utc=max(start, summary["start"]))
            self._write(row, state=STATE_LIVE, state_detail=None,
                        actual_start_utc=store_utc(began),
                        actual_end_utc=None,
                        start_delay_sec=int((began - start).total_seconds()),
                        participants_now=in_now, peak_participants=peak,
                        distinct_participants=distinct, together_sec=together,
                        last_polled_at=store_utc(now))
            return

        # Not live (or live for a later session on the same link).
        if row["actual_start_utc"]:
            # It ran and has ended or paused. The first poll that finds it
            # gone is its end (errs late, never early); the report replaces it.
            self.store.close_open_segments(row["id"], now)
            self._write(row, state=self._verdict(row), state_detail=None,
                        actual_end_utc=row["actual_end_utc"] or store_utc(now),
                        participants_now=0, last_polled_at=store_utc(now))
        elif now < start + grace:
            self._write(row, state=STATE_WAITING, state_detail=None,
                        participants_now=None, last_polled_at=store_utc(now))
        else:
            self._write(row, state=STATE_NOT_STARTED,
                        state_detail=NO_LIVE_MEETING, participants_now=None,
                        last_polled_at=store_utc(now))

    def _verdict(self, row, delay_sec=None):
        if delay_sec is None:
            delay_sec = row["start_delay_sec"] or 0
        grace = self.settings.late_start_grace_min * 60
        return STATE_LATE_START if delay_sec > grace else STATE_COMPLETED

    # -- after ----------------------------------------------------------

    def _after_phase(self, row, ctx, now, start, end):
        settings = self.settings
        first_read = end + timedelta(minutes=settings.report_delay_min)
        cutoff = end + timedelta(minutes=settings.report_cutoff_min)
        if now < first_read:
            self._provisional(row, now)
            return
        attempted = parse_stored_utc(row["report_attempted_at"])
        if attempted is not None and now < cutoff and \
                now - attempted < timedelta(minutes=settings.report_retry_min):
            return
        try:
            self._read_report(row, ctx, now, start, end, cutoff)
        except ZoomError as e:
            # Zoom failed: retry; at the cutoff, settle on live figures.
            self._record_error(e)
            if now >= cutoff:
                self._settle_without_report(
                    row, now, f"Zoom API error at the cutoff: {e}")
            else:
                self._write(row, state_detail=f"Zoom API error: {e}",
                            report_attempted_at=store_utc(now))

    def _read_report(self, row, ctx, now, start, end, cutoff):
        meeting_id = row["meeting_id"]
        try:
            instances = ctx.instances(meeting_id)
        except ZoomNotFound:
            if not row["actual_start_utc"]:
                self._attempted(row, now, cutoff, STATE_UNKNOWN,
                                NOT_ON_ACCOUNT)
                return
            # Seen live, so it *is* ours; the list has not caught up.
            instances = []

        # Match by overlap, not identity (see the module docstring).
        candidates = [i for i in instances if i["start"] is not None
                      and start - INSTANCE_LOOKBACK <= i["start"] < end]
        overlapping, pending = [], False
        for instance in candidates:
            report = ctx.report(instance["uuid"])
            if report is None or report["start"] is None \
                    or report["end"] is None:
                pending = True               # the report has not caught up
                continue
            if report["start"] < end and report["end"] > start:
                overlapping.append((instance, report))
        # An instance still running past the end is not in the past list
        # yet; check live unless a reported instance already covers the end.
        if not any(report["end"] >= end for _i, report in overlapping):
            live = ctx.live(meeting_id)
            if live is not None and live[0]["start"] < end:
                pending = True

        if overlapping and (not pending or now >= cutoff):
            self._finalise_from_report(row, ctx, now, start, end, overlapping,
                                       partial=pending)
        elif now >= cutoff:
            self._settle_without_report(row, now, None)
        else:
            self._provisional(row, now, attempted=True)

    def _settle_without_report(self, row, now, why):
        """The cutoff has passed with no usable report: final either way."""
        if row["actual_start_utc"]:
            self._finalise(row, now, state=self._verdict(row),
                           state_detail=why or "Zoom's report never arrived; "
                                               "figures are from live polling",
                           participants_now=0)
        elif why:
            self._finalise(row, now, state=STATE_UNKNOWN, state_detail=why,
                           participants_now=None)
        else:
            self._finalise(row, now, state=STATE_NOT_STARTED,
                           state_detail="No Zoom meeting overlapped "
                                        "the session",
                           participants_now=None)

    def _provisional(self, row, now, attempted=False):
        """Between the end and the final report: the best answer so far."""
        fields = {"participants_now": 0 if row["actual_start_utc"] else None}
        if attempted:
            fields["report_attempted_at"] = store_utc(now)
        if row["actual_start_utc"]:
            self.store.close_open_segments(row["id"], now)
            fields.update(state=self._verdict(row),
                          state_detail=AWAITING_REPORT)
        elif row["last_polled_at"]:
            fields.update(state=STATE_NOT_STARTED,
                          state_detail=AWAITING_REPORT)
        else:
            # Never polled while it ran: no evidence either way yet.
            fields.update(state=STATE_UNKNOWN, state_detail=AWAITING_REPORT)
        self._write(row, **fields)

    def _attempted(self, row, now, cutoff, state, detail):
        if now >= cutoff:
            self._finalise(row, now, state=state, state_detail=detail,
                           participants_now=None)
        else:
            self._write(row, state=state, state_detail=detail,
                        participants_now=None,
                        report_attempted_at=store_utc(now))

    def _finalise_from_report(self, row, ctx, now, start, end, overlapping,
                              partial):
        # One key map across every instance, so a rejoin counts once.
        keys = ParticipantKeys()
        clipped = []
        for instance, report in overlapping:
            segments = ctx._call(ctx.client.report_participants,
                                 instance["uuid"], keys)
            clipped.extend(clip_segments(segments, start, end,
                                         default_leave=report["end"]))
        began = min(report["start"] for _i, report in overlapping)
        ended = max(report["end"] for _i, report in overlapping)
        delay = int((began - start).total_seconds())
        self.store.replace_segments(row["id"],
                                    [(j, lv) for _k, j, lv in clipped])
        self._finalise(
            row, now, state=self._verdict(row, delay),
            state_detail=("Part of Zoom's report was still missing at the "
                          "cutoff" if partial else None),
            actual_start_utc=store_utc(began), actual_end_utc=store_utc(ended),
            start_delay_sec=delay, participants_now=0,
            peak_participants=peak_concurrent(clipped, end),
            distinct_participants=len({k for k, _j, _l in clipped}),
            together_sec=together_seconds(clipped, end))

    def _finalise(self, row, now, **fields):
        fields["finalized_at"] = store_utc(now)
        fields["report_attempted_at"] = store_utc(now)
        self._write(row, **fields)

    # -- errors and writes ---------------------------------------------

    def _zoom_failed(self, row, error):
        """A Zoom read failed (not a 404, not a 429). A session already
        seen live keeps its state; one with nothing known reads unknown."""
        detail = f"Zoom API error: {error}"
        if row["actual_start_utc"]:
            self._write(row, state_detail=detail)
        else:
            self._write(row, state=STATE_UNKNOWN, state_detail=detail)

    def _write(self, row, **fields):
        """Write only the fields that changed."""
        changed = {k: v for k, v in fields.items() if row.get(k) != v}
        if not changed:
            return
        self.store.update_observation(row["id"], **changed)
        row.update(changed)


