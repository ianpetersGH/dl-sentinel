"""Scheduler: materializes series and moves occurrences pending -> active -> completed.

An occurrence row is the only persistent handle on a live call, so the
unsupervised daemon thread wraps every tick and never drops one.
"""

import time
from datetime import timedelta, timezone

from .closures import open_participants
from .db import parse_json_list
from .destinations import (
    KIND_EXTERNAL,
    KIND_VMR,
    MODE_BRIDGED,
    MODE_DIRECT,
    canonical_destination,
    registry_row,
    resolve_series_destination,
)
from .constants import (
    HEARTBEAT_SCHEDULER,
    LIVE_OCCURRENCE_STATUSES,
    SCHEDULER_TICK_SEC,
    SERVICE_EVENT_DEVICE,
    SEV_CRITICAL,
    SEV_INFO,
    SEV_WARNING,
)
from .materialize import Materializer
from .orchestrator import SESSION_ACTIVE, SESSION_FAILED, SESSION_PARTIAL
from .periodic import PeriodicThread
from .readiness import compute_class_readiness, compute_handoffs
from .teardown import end_occurrence
from .timeutil import DEFAULT_TIMEZONE, get_zone, now_utc, occurrence_window

MATERIALIZE_HOUR = 2              # nightly re-expansion at 02:00 local
READINESS_LEAD_SEC = 600          # pre-bell readiness check
CLOCK_JUMP_TOLERANCE_SEC = 120    # wall vs monotonic drift worth recording
OVERSLEEP_FACTOR = 4              # tick took this many times longer than asked
STALE_SWEEP_ALERT_CAP = 5         # individual stale-sweep alerts before one summary
QUALITY_POLL_SEC = 30
MIDCALL_CHECK_SEC = 60            # how often a running class is re-examined

class SchedulerThread(PeriodicThread):
    """Background thread that triggers occurrences (connect/disconnect) at schedule time."""

    label = "Scheduler"

    def __init__(self, db, orchestrator, log_fn, alerter=None, config=None,
                 poll_interval=SCHEDULER_TICK_SEC,
                 now_fn=now_utc,
                 timezone_name=DEFAULT_TIMEZONE, monotonic_fn=time.monotonic,
                 fleet_fn=None, registered_aliases_fn=None,
                 runtime_snapshot_fn=None, publish_aliases_fn=None,
                 runtime_current_fn=None):
        super().__init__("SchedulerThread", poll_interval)
        self.db = db
        self.orchestrator = orchestrator
        self.log = log_fn
        self.alerter = alerter
        # The materializer's room list and the readiness check read it.
        self.config = config
        # Both optional; with no fleet the T-10 readiness check is skipped.
        self.runtime_snapshot_fn = runtime_snapshot_fn
        self.publish_aliases_fn = publish_aliases_fn
        self.runtime_current_fn = runtime_current_fn
        self.fleet_fn = fleet_fn
        self.registered_aliases_fn = registered_aliases_fn
        self.now = now_fn
        self.tz = get_zone(timezone_name)
        self.monotonic = monotonic_fn
        self._materialized_date = None
        self._swept_date = None
        self._alerted = set()          # occurrence ids already escalated
        self._last_quality_at = {}     # occurrence id -> monotonic timestamp
        self._last_monitor_at = {}     # occurrence id -> monotonic timestamp
        self._last_adhoc_monitor_at = {}   # session id -> monotonic timestamp
        self._readiness_generation = None
        self._readiness_checked = set()     # occurrence ids checked at T-10
        self._last_tick = None         # (wall, monotonic) of the previous tick
        self._needs_materialize = False
        # Aliases known on Pexip after the last good sync; None means unknown.
        self.known_vmr_aliases = None

    def trigger_materialize(self):
        """Request an immediate materialization and VMR sync pass on the next tick."""
        self._needs_materialize = True

    # -- the tick -----------------------------------------------------

    def tick(self):
        """One scheduler pass, driven by the thread or directly by tests.
        Firing uses UTC instants; date bookkeeping uses local wall clock."""
        now = self._now_utc()
        local = now.astimezone(self.tz)
        self._check_clock(now, local)
        self._maybe_materialize(local)
        self._sweep_stale(now, local)
        live = self._check_occurrences(now, local)
        self._maybe_monitor_adhoc_sessions()
        # Last, so the heartbeat means a whole pass completed.
        self.db.record_heartbeat(HEARTBEAT_SCHEDULER,
                                 detail=f"{live} class(es) in window")

    def _now_utc(self):
        """Aware UTC from now_fn, which returns an aware datetime."""
        return self.now().astimezone(timezone.utc)

    def _check_clock(self, now, local):
        """Log and record a clock jump or an oversleeping tick."""
        mono = self.monotonic()
        if self._last_tick is not None:
            prev_wall, prev_mono = self._last_tick
            elapsed_mono = mono - prev_mono
            elapsed_wall = (now - prev_wall).total_seconds()
            drift = elapsed_wall - elapsed_mono
            # Naive local, like every other event timestamp.
            event_ts = local.replace(tzinfo=None).isoformat()

            if abs(drift) > CLOCK_JUMP_TOLERANCE_SEC:
                direction = "forward" if drift > 0 else "backward"
                detail = f"moved {direction} by about {abs(drift):.0f}s"
                self.db.fleet.record_event(SERVICE_EVENT_DEVICE, event_ts,
                                           "clock_jump", detail=detail)
                self.log(f"Scheduler: host clock {detail} against elapsed "
                         f"time; check NTP.")
            elif elapsed_mono > self.interval * OVERSLEEP_FACTOR:
                detail = f"tick took {elapsed_mono:.0f}s of {self.interval}s"
                self.db.fleet.record_event(SERVICE_EVENT_DEVICE, event_ts,
                                           "scheduler_oversleep", detail=detail)
                self.log(f"Scheduler: {detail}; classes may have started "
                         f"late.")
        self._last_tick = (now, mono)

    def _maybe_materialize(self, local):
        """Expand series at startup, on request, and once a day after MATERIALIZE_HOUR."""
        today = local.strftime("%Y-%m-%d")
        if not self._needs_materialize:
            if self._materialized_date == today:
                return
            if self._materialized_date is not None and local.hour < MATERIALIZE_HOUR:
                return
        self._materialized_date = today
        self._needs_materialize = False

        runtime = self.runtime_snapshot_fn() if self.runtime_snapshot_fn else None
        config = runtime.config if runtime else self.config
        client = runtime.pexip if runtime else self.orchestrator.pexip
        mat = Materializer(self.db, log_fn=self.log,
                           timezone_name=str(self.tz),
                           devices=config.devices if config else None)
        mat.run()
        aliases = mat.sync_vmrs(client, alert_fn=self._alert)
        # A previous node's delayed response must not refill a cleared cache.
        if aliases is not None:
            if runtime and self.publish_aliases_fn:
                self.publish_aliases_fn(runtime, aliases)
            else:
                self.known_vmr_aliases = aliases

    def _sweep_stale(self, now, local):
        """Resolve occurrences left from previous days, once per day.

        Every stale occurrence is torn down or marked missed; past
        STALE_SWEEP_ALERT_CAP the rest are summarized in one alert.
        """
        today = local.strftime("%Y-%m-%d")
        if self._swept_date == today:
            return
        self._swept_date = today

        missed_count = 0
        torn_down_count = 0
        for occ in self.db.schedule.get_stale_occurrences(today):
            # A class across local midnight is dated yesterday but may be live.
            try:
                _, end_dt = self._window(occ)
            except ValueError:
                end_dt = None
            if end_dt is not None and now < end_dt:
                continue

            if (occ.get("status") == "paused"
                    or (occ.get("paused") and occ["status"] == "pending")):
                continue

            resolved_so_far = missed_count + torn_down_count
            alert = resolved_so_far < STALE_SWEEP_ALERT_CAP
            if occ["status"] == "pending":
                self._mark_missed(occ, "service was not running during the "
                                  "class window", alert=alert)
                missed_count += 1
            else:
                self.log(f"Scheduler: occurrence {occ['occurrence_id']} "
                         f"({occ['name']}, {occ['date']}) still {occ['status']} "
                         f"from a previous day — forcing teardown")
                self._end_occurrence(occ, alert=alert)
                torn_down_count += 1

        total = missed_count + torn_down_count
        if total > STALE_SWEEP_ALERT_CAP:
            self._alert("Stale Class Backlog Resolved",
                        f"{total} occurrence(s) left over from a previous "
                        f"outage were resolved on this tick ({missed_count} "
                        f"missed, {torn_down_count} torn down). Only the "
                        f"first {STALE_SWEEP_ALERT_CAP} were individually "
                        f"alerted, to avoid flooding the alert queue — check "
                        f"the schedule and call log for the rest.",
                        severity=SEV_INFO)

    def _check_occurrences(self, now, local):
        # Yesterday too, for classes that run past local midnight.
        dates = {local.strftime("%Y-%m-%d"),
                 (local - timedelta(days=1)).strftime("%Y-%m-%d")}
        seen = set()
        starts = []

        # Ends before starts: _end_occurrence is synchronous, so a room freed
        # this tick is on-hook before a back-to-back class dials it.
        for date_str in sorted(dates):
            for occ in self.db.schedule.get_pending_occurrences_for_day(date_str):
                if occ["occurrence_id"] in seen:
                    continue
                seen.add(occ["occurrence_id"])
                # Pause prevents future starts. A call already owned by this
                # occurrence must still be monitored and ended at its bell.
                if (occ.get("status") == "paused"
                        or (occ.get("paused") and occ["status"] == "pending")):
                    continue
                try:
                    start_dt, end_dt = self._window(occ)
                except ValueError as e:
                    self.log(f"Scheduler: occurrence {occ['occurrence_id']} has an "
                             f"unusable time window ({e}); skipping")
                    continue

                if occ["status"] == "pending":
                    self._maybe_check_readiness(occ, now, start_dt)
                    if now >= end_dt:
                        self._mark_missed(occ, "trigger never fired")
                    elif now >= start_dt:
                        # At the bell (or late after a restart), after this
                        # tick's teardowns.
                        starts.append(occ)
                elif occ["status"] in LIVE_OCCURRENCE_STATUSES:
                    # The final monitor may finish between ticks. Fold its
                    # result into the outcome before teardown at the bell.
                    self._reconcile_occurrence(occ)
                    if now >= end_dt:
                        self._end_occurrence(occ)
                    else:
                        self._maybe_monitor_legs(occ, end_dt)
                        self._maybe_sample_quality(occ)

        # One registry read per tick, and only when something starts.
        destinations = self.db.schedule.list_external_destinations() if starts else {}
        for occ in starts:
            self._start_occurrence(occ, now, destinations)

        return len(seen)

    def _window(self, occ):
        """The occurrence's UTC window, including any extension."""
        return occurrence_window(occ, self.tz)

    def _ends_in_sec(self, end_dt):
        """Seconds from now to `end_dt`, read fresh; the orchestrator keeps it monotonic."""
        return (end_dt - self._now_utc()).total_seconds()

    # -- occurrence transitions ---------------------------------------

    def _start_occurrence(self, occ, now, destinations):
        with self.orchestrator.occurrence_command(occ["occurrence_id"]):
            return self._start_occurrence_locked(occ, now, destinations)

    def _start_occurrence_locked(self, occ, now, destinations):
        occ_id = occ["occurrence_id"]
        participants = self._participants(occ)
        if participants is None:
            self.db.schedule.update_occurrence_status(occ_id, "failed")
            self._alert("Class Failed to Start",
                        f"{occ['name']} ({occ['date']}): participant list is unreadable.",
                        severity=SEV_CRITICAL, occurrence_id=occ_id)
            return

        destination, kind, _needs_vmr = resolve_series_destination(
            occ, destinations or {})
        if kind == KIND_EXTERNAL and not destination:
            # The registry row is gone. Fail it here with a precise alert
            # rather than let connect_now report a generic dial failure.
            self.db.schedule.update_occurrence_status(occ_id, "failed")
            self.log(f"Scheduler: occurrence {occ_id} ({occ['name']}, "
                     f"{occ['date']}) has no destination — external room "
                     f"{occ.get('external_destination_id')} is not registered")
            self._alert("Class Failed to Start",
                        f"{occ['name']} ({occ['date']}): the external room it "
                        f"is scheduled on (id "
                        f"{occ.get('external_destination_id')}) is no longer "
                        f"registered, so there is nothing to dial. No room was "
                        f"called. Point the series at a registered external "
                        f"room, or at a VMR.",
                        severity=SEV_CRITICAL, occurrence_id=occ_id)
            return

        if not self.db.schedule.claim_occurrence(occ_id, expect="pending", to="starting"):
            return

        try:
            session_id = self.orchestrator.connect_now(
                participants, destination, occurrence_id=occ_id,
                # Stated only for an external class; None lets connect_now
                # classify a free-text alias.
                destination_kind=(kind if kind == KIND_EXTERNAL else None),
                # Unreadable JSON means no external sites, not a failed class.
                external_sites=self._external_sites(occ, destinations,
                                                    participants),
                # Frozen onto the session; rows without the column mean "on".
                auto_reconnect=bool(occ.get("auto_reconnect", 1)),
                # Refreshed on every monitor pass, so an extension moves it.
                ends_in_sec=self._ends_in_sec(self._window(occ)[1]))
        except Exception as e:
            self.db.schedule.update_occurrence_status(occ_id, "failed", session_id=None)
            self.log(f"Scheduler: Failed to start occurrence {occ_id}: {e}")
            self._alert("Class Failed to Start", f"{occ['name']} ({occ['date']}): {e}",
                        severity=SEV_CRITICAL, occurrence_id=occ_id)
            return

        self.db.schedule.update_occurrence_status(occ_id, "active", session_id=session_id)
        self.log(f"Scheduler: Started occurrence {occ_id} for series "
                 f"{occ['name']} (Session {session_id})")

    def _reconcile_occurrence(self, occ):
        """Fold the leg outcome into the DB and the row this tick may end."""
        if occ.get("ended_at"):
            return
        session_id = occ["session_id"]
        if session_id is None:
            return
        state = self.orchestrator.session_state(session_id)
        if state is None:
            return          # session predates a restart; teardown handles it

        occ_id = occ["occurrence_id"]
        if state == SESSION_FAILED and occ["status"] != "failed":
            self.db.schedule.update_occurrence_status(occ_id, "failed")
            occ["status"] = "failed"
            if self.orchestrator.all_rooms_held_for_p2p(session_id):
                # Every room is in a point-to-point call with another room
                # of this class: warn, and keep it live so retries dial in.
                self._alert_once(occ_id, "Class Failed to Connect",
                                 f"{occ['name']} ({occ['date']}): its rooms "
                                 f"are in a point-to-point call with each "
                                 f"other and were not dialled into "
                                 f"{self._destination_label(occ)}. They will "
                                 f"be dialled in once that call ends, or use "
                                 f"Re-dial on the board.",
                                 severity=SEV_WARNING)
                return
            self._alert_once(occ_id, "Class Failed to Connect",
                             f"{occ['name']} ({occ['date']}): no room connected to "
                             f"{self._destination_label(occ)}.",
                             severity=SEV_CRITICAL)
        elif state == SESSION_PARTIAL and occ["status"] != "degraded":
            self.db.schedule.update_occurrence_status(occ_id, "degraded")
            occ["status"] = "degraded"
            self._alert_once(occ_id, "Class Degraded",
                             f"{occ['name']} ({occ['date']}): some rooms did not "
                             f"connect to {self._destination_label(occ)}.")
        elif state == SESSION_ACTIVE and occ["status"] == "failed":
            # It recovered, but did not run cleanly. Keep that history in
            # the same outcome used when only some rooms recovered.
            self.db.schedule.update_occurrence_status(occ_id, "degraded")
            occ["status"] = "degraded"

    def _destination_label(self, occ):
        """What the class dialled, for alerts: the alias or registered name."""
        if occ["vmr_alias"]:
            return occ["vmr_alias"]
        room = registry_row(self.db.schedule.list_external_destinations(),
                            occ.get("external_destination_id"))
        return room["name"] if room else "external destination (no longer registered)"

    def _maybe_monitor_legs(self, occ, end_dt):
        """Have the orchestrator check a running class for dropped rooms.

        Rate-limited to MIDCALL_CHECK_SEC; `end_dt` includes any extension.
        """
        session_id = occ["session_id"]
        if session_id is None:
            return
        occ_id = occ["occurrence_id"]
        mono = self.monotonic()
        last = self._last_monitor_at.get(occ_id)
        if last is not None and mono - last < MIDCALL_CHECK_SEC:
            return
        self._last_monitor_at[occ_id] = mono

        try:
            self.orchestrator.monitor_session(
                session_id, ends_in_sec=self._ends_in_sec(end_dt))
        except Exception as e:
            self.log(f"Scheduler: leg monitoring failed for occurrence "
                     f"{occ_id} ({e})")

    def _maybe_monitor_adhoc_sessions(self):
        """The mid-call drop check for Connect Now sessions, rate-limited per session."""
        live_ids = set(self.orchestrator.adhoc_session_ids())
        mono = self.monotonic()
        for session_id in live_ids:
            last = self._last_adhoc_monitor_at.get(session_id)
            if last is not None and mono - last < MIDCALL_CHECK_SEC:
                continue
            self._last_adhoc_monitor_at[session_id] = mono
            try:
                self.orchestrator.monitor_session(session_id)
            except Exception as e:
                self.log(f"Scheduler: leg monitoring failed for ad-hoc "
                         f"session {session_id} ({e})")
        # Prune bookkeeping for sessions no longer live.
        for session_id in set(self._last_adhoc_monitor_at) - live_ids:
            self._last_adhoc_monitor_at.pop(session_id, None)

    def _maybe_sample_quality(self, occ):
        """Apply the last quality verdict and start a sample every QUALITY_POLL_SEC.

        Sampling runs on its own thread; a sustained breach marks the class
        degraded, one pass later at most.
        """
        session_id = occ["session_id"]
        if session_id is None:
            return
        occ_id = occ["occurrence_id"]
        degraded = self.orchestrator.degraded_legs(session_id)
        if degraded:
            if occ["status"] != "degraded":
                self.db.schedule.update_occurrence_status(occ_id, "degraded")
            self._alert_once(occ_id, "Class Quality Degraded",
                             f"{occ['name']} ({occ['date']}): sustained packet "
                             f"loss on {', '.join(sorted(degraded))}. The rooms "
                             f"are connected but the class may be unusable.")

        mono = self.monotonic()
        last = self._last_quality_at.get(occ_id)
        if last is not None and mono - last < QUALITY_POLL_SEC:
            return
        self._last_quality_at[occ_id] = mono

        try:
            self.orchestrator.sample_quality(session_id, background=True)
        except Exception as e:
            self.log(f"Scheduler: quality sampling failed for occurrence "
                     f"{occ_id} ({e})")

    def _maybe_check_readiness(self, occ, now, start_dt):
        """Once per class, inside the T-10 window, alert if it is not ready.

        Reads the fleet snapshot, VMR cache and probe log; never dials.
        """
        runtime = self.runtime_snapshot_fn() if self.runtime_snapshot_fn else None
        if runtime and runtime.generation != self._readiness_generation:
            # Only this scheduler thread owns the set. A check that finishes
            # after reload cannot suppress the next generation's recheck.
            self._readiness_checked.clear()
            self._readiness_generation = runtime.generation
        occ_id = occ["occurrence_id"]
        if occ_id in self._readiness_checked:
            return
        # Only before the bell; after it the real leg outcomes answer.
        if now < start_dt - timedelta(seconds=READINESS_LEAD_SEC) or now >= start_dt:
            return
        # Without fleet or config every room would read as a blocker.
        if self.fleet_fn is None or self.config is None:
            return
        participants = self._participants(occ)
        if not participants:
            return          # _start_occurrence owns the unreadable-list alert

        config = runtime.config if runtime else self.config
        try:
            fleet = runtime.fleet if runtime else (self.fleet_fn() or {})
            registered = (runtime.registered_aliases if runtime else
                          self.registered_aliases_fn() if self.registered_aliases_fn else None)
            # The resolved destination lets a room already in this class
            # read as connected rather than busy.
            destinations = self.db.schedule.list_external_destinations()
            destination, _kind, _needs = resolve_series_destination(
                occ, destinations)
            readiness = compute_class_readiness(
                participants=participants,
                vmr_alias=occ["vmr_alias"],
                destination=destination,
                fleet=fleet,
                config_devices=config.devices,
                known_vmr_aliases=runtime.known_vmr_aliases if runtime else self.known_vmr_aliases,
                dialout_probes=self.db.fleet.latest_dialout_probes(),
                registered_aliases=registered,
                # Probes are recorded in naive host-local observation time.
                now=now.astimezone().replace(tzinfo=None),
                # Direct-external classes skip the VMR check by kind.
                destination_kind=occ.get("destination_kind"),
                external_mode=occ.get("external_mode"),
                dial_direction=config.dial_direction,
                handoffs=self._handoffs(occ, start_dt, destinations),
                pexip_configured=(runtime.pexip if runtime else self.orchestrator.pexip) is not None,
            )
        except Exception as e:
            self.log(f"Scheduler: readiness check failed for occurrence "
                     f"{occ_id} ({e})")
            return

        if runtime and self.runtime_current_fn and not self.runtime_current_fn(runtime.generation):
            return
        self._readiness_checked.add(occ_id)
        if readiness.get("ready"):
            return
        reasons = readiness.get("reasons") or ["reason unknown"]
        minutes = max(1, int((start_dt - now).total_seconds() // 60))
        self.log(f"Scheduler: occurrence {occ_id} ({occ['name']}, "
                 f"{occ['date']}) is not ready {minutes}m out — "
                 f"{'; '.join(reasons)}")
        self._alert_once(occ_id, "Class Not Ready",
                         f"{occ['name']} ({occ['date']}) starts at "
                         f"{occ['start_time']}, in about {minutes} minute(s), "
                         f"and is not ready: {'; '.join(reasons)}.",
                         severity=SEV_CRITICAL)

    def _handoffs(self, occ, start_dt, destinations):
        """Read the same handoff map used by the class board."""
        occurrences = [other
                       for date in {occ["date"], start_dt.astimezone(self.tz).date().isoformat()}
                       for other in self.db.schedule.get_pending_occurrences_for_day(date)]
        return compute_handoffs(occ, start_dt, occurrences, destinations, self.tz)

    def _end_occurrence(self, occ, alert=True):
        """Hang the class up through teardown.end_occurrence (shared with End Class).
        `alert=False` records failures without the immediate alert."""
        failures = end_occurrence(
            self.db, self.orchestrator, occ,
            participants=self._participants(occ),
            alert_fn=self._alert if alert else None,
            log_fn=self.log, reason="Scheduler")
        self._forget_occurrence(occ["occurrence_id"])
        return failures

    def _mark_missed(self, occ, why, alert=True):
        occ_id = occ["occurrence_id"]
        self.db.schedule.update_occurrence_status(occ_id, "missed")
        self.log(f"Scheduler: occurrence {occ_id} ({occ['name']}, {occ['date']}) "
                 f"MISSED — {why}")
        if alert:
            self._alert_once(occ_id, "Class Missed",
                             f"{occ['name']} on {occ['date']} at {occ['start_time']} "
                             f"never connected — {why}.", severity=SEV_CRITICAL)
        self._forget_occurrence(occ_id)

    def _forget_occurrence(self, occ_id):
        """Drop this occurrence's per-tick bookkeeping once it is terminal."""
        self._last_quality_at.pop(occ_id, None)
        self._last_monitor_at.pop(occ_id, None)
        self._readiness_checked.discard(occ_id)
        self._alerted = {key for key in self._alerted if key[0] != occ_id}

    def _external_sites(self, occ, destinations, participants):
        """Every non-codec participant: recorded external sites plus a bridged far end.

        Non-object entries are dropped; unreadable JSON means no sites, never
        a failed class.
        """
        sites = [site for site in
                 (parse_json_list(occ.get("external_sites") or "[]") or [])
                 if isinstance(site, dict)]
        bridged = self._bridged_site(occ, destinations, sites, participants)
        if bridged is None:
            return sites
        return sites + [bridged]

    def _bridged_site(self, occ, destinations, sites, participants):
        """The far-end bridge of a bridged class as one external site, else None.

        Degrades rather than raises: a registry problem must not stop the
        rooms dialling.
        """
        if (occ.get("destination_kind") or KIND_VMR) != KIND_EXTERNAL:
            return None
        if (occ.get("external_mode") or MODE_DIRECT) != MODE_BRIDGED:
            return None

        # The resolver answers a bridged class with its alias; the bridge
        # comes from the registry row, by the same id rule.
        row = registry_row(destinations or {},
                           occ.get("external_destination_id"))
        destination = ((row or {}).get("destination") or "").strip()
        if self.orchestrator.pexip is None:
            # Only Pexip dials the far end into the conference. Say so rather
            # than let the orchestrator drop the site with a log line.
            self.log(f"Scheduler: occurrence {occ['occurrence_id']} "
                     f"({occ['name']}, {occ['date']}) is bridged but no Pexip "
                     f"is configured — the rooms dial the VMR, nothing dials "
                     f"{destination or 'the bridge'}")
            self._alert("Class Bridge Not Dialled",
                        f"{occ['name']} ({occ['date']}) is bridged through a "
                        f"VMR, but no Pexip is configured, so nothing can dial "
                        f"the far end ({destination or 'unregistered'}). The "
                        f"rooms are joining the VMR on their own. Make the "
                        f"series direct, so each room dials the far end "
                        f"itself.",
                        severity=SEV_CRITICAL,
                        occurrence_id=occ["occurrence_id"])
            return None
        if not destination:
            # Missing registry row: the rooms still join the VMR and the
            # operator can dial the bridge in by hand.
            self.log(f"Scheduler: occurrence {occ['occurrence_id']} "
                     f"({occ['name']}, {occ['date']}) is bridged but external "
                     f"room {occ.get('external_destination_id')} is not "
                     f"registered — the rooms dial the VMR, nothing dials the "
                     f"bridge")
            self._alert("Class Bridge Not Dialled",
                        f"{occ['name']} ({occ['date']}) is bridged through a "
                        f"VMR, but the external room it names (id "
                        f"{occ.get('external_destination_id')}) is no longer "
                        f"registered. The rooms are joining the VMR; nobody "
                        f"dialled the far end. Dial the bridge into the "
                        f"conference by hand, then re-point the series at a "
                        f"registered external room.",
                        severity=SEV_CRITICAL,
                        occurrence_id=occ["occurrence_id"])
            return None

        # The same bridge may already be a recorded site; compare canonically
        # so it is not dialled into the conference twice.
        canonical = canonical_destination(destination)
        if any(canonical_destination(site.get("destination")) == canonical
               for site in sites):
            self.log(f"Scheduler: occurrence {occ['occurrence_id']} "
                     f"({occ['name']}) already carries {destination} as an "
                     f"external site; not dialling it twice")
            return None

        return {"site": self._site_name(occ, row, sites, participants),
                "destination": destination,
                # Stated, since classify() only knows zoomcrc.com.
                "kind": KIND_EXTERNAL}

    def _site_name(self, occ, row, sites, participants):
        """The call-log name for the bridge: its registry name, suffixed if taken.

        A duplicate participant name would fail the whole class.
        """
        base = ((row or {}).get("name") or "").strip()
        if not base:
            # A blank name would be refused like a duplicate.
            base = f"external room {occ.get('external_destination_id')}"

        taken = {str(name).strip() for name in participants or []}
        taken |= {(site.get("site") or "").strip() for site in sites}
        if base not in taken:
            return base
        suffix = 2
        while f"{base} ({suffix})" in taken:
            suffix += 1
        name = f"{base} ({suffix})"
        self.log(f"Scheduler: occurrence {occ['occurrence_id']} already has a "
                 f"participant called {base!r}; dialling its external room as "
                 f"{name!r}")
        return name

    @staticmethod
    def _participants(occ):
        # None, not []: an unreadable list fails the class loudly. Rooms
        # left out by a district closure are excluded.
        return open_participants(occ)

    # -- alerting -----------------------------------------------------

    def _alert(self, title, message, severity=SEV_WARNING, occurrence_id=None):
        if self.alerter:
            self.alerter.notify(title, message, severity=severity,
                                occurrence_id=occurrence_id)

    def _alert_once(self, occ_id, title, message, severity=SEV_WARNING):
        """One escalation per (occurrence, title)."""
        key = (occ_id, title)
        if key in self._alerted:
            return
        self._alerted.add(key)
        self._alert(title, message, severity=severity, occurrence_id=occ_id)
