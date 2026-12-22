"""Expands recurring Series into distinct Occurrences and reconciles VMRs on Pexip."""

from datetime import datetime, timedelta

from .closures import closure_plan, encode_rooms, school_map
from .constants import CANCELLED_OCCURRENCE_STATUS, SERVICE_EVENT_DEVICE
from .destinations import expects_outside_participant
from .timeutil import DEFAULT_TIMEZONE, NONEXISTENT, get_zone, local_today_in, parse_local, store_utc

MATERIALIZE_HORIZON_DAYS = 14
# A listing holding none of at least this many created VMRs is a bad
# listing, not that many deletions (see _listing_lost_every_vmr).
VMR_MASS_MISSING_MIN = 3
# Tag on every VMR we provision, per alias (shared across occurrences).
VMR_TAG = "dl-sentinel"


def is_managed_tag(tag):
    """True for a tag DL Sentinel puts on rooms it manages (the smoke
    check's "dl-sentinel-smoke" is deliberately not one)."""
    tag = str(tag or "")
    return tag == VMR_TAG or tag.startswith(VMR_TAG + ":")


def vmr_tag_for(vmr_id=None):
    """The tag for a VMR we provision, with the managed record's id if any."""
    return f"{VMR_TAG}:{vmr_id}" if vmr_id else VMR_TAG


class Materializer:
    """Expands recurring Series into distinct Occurrences in the database."""

    def __init__(self, db, horizon_days=MATERIALIZE_HORIZON_DAYS, log_fn=None,
                 timezone_name=DEFAULT_TIMEZONE, devices=None):
        self.db = db
        self.horizon_days = horizon_days
        self.log = log_fn or (lambda msg: None)
        self.tz = get_zone(timezone_name)
        # {room: school}; None without config, and closures are then ignored.
        self.schools = school_map(devices) if devices is not None else None

    def run(self):
        """Materialize occurrences for all series within the horizon.

        A malformed series is logged and skipped. The pass holds the DB lock
        so a concurrent schedule edit cannot land mid-pass and be undone from
        a stale reading; sync_vmrs (Pexip I/O) runs outside it.
        """
        with self.db.locked():
            return self._run()

    def _backfill_instants(self):
        """Store the UTC window of any occurrence written without one, from
        its date and its series' local times. Cheap when none is missing."""
        for occ_id, date, start_time, end_time in (
                self.db.schedule.occurrences_without_instants()):
            try:
                start, _ = parse_local(date, start_time, self.tz)
                end, _ = parse_local(date, end_time, self.tz)
            except (TypeError, ValueError) as e:
                self.log(f"Scheduler: occurrence {occ_id} has no usable "
                         f"window ({e}); leaving it unplaced")
                continue
            self.db.schedule.set_occurrence_instants(occ_id, store_utc(start),
                                                     store_utc(end))

    def _run(self):
        self._backfill_instants()
        # "Today" in the configured zone, not the host's.
        today = datetime.strptime(local_today_in(self.tz), "%Y-%m-%d")
        horizon_dt = today + timedelta(days=self.horizon_days)
        exceptions = self.db.schedule.get_exception_days()
        # Cancellations are a rule table read every pass, so a deleted row
        # can never resurrect a cancelled class.
        cancelled = {(c["series_id"], c["date"])
                     for c in self.db.schedule.get_cancellations()}
        closures = self.db.schedule.closures_by_date(since_date=today.strftime("%Y-%m-%d"))
        if closures and self.schools is None:
            self.log("Scheduler: district closures are recorded but this pass "
                     "has no room list to apply them with; ignoring them")
            closures = {}

        created = 0
        for s in self.db.schedule.list_series():
            try:
                created += self._expand(s, today, horizon_dt, exceptions,
                                        cancelled, closures)
            except Exception as e:
                self.log(f"Scheduler: skipping malformed series "
                         f"{s.get('id')} ({s.get('name')!r}): {e}")
        return created

    def _expand(self, s, today, horizon_dt, exceptions, cancelled=frozenset(),
                closures=None):
        days = {int(d) for d in s["days_of_week"].split(",") if d.strip()}
        if not days:
            raise ValueError("no days_of_week set")
        start_date = datetime.strptime(s["start_date"], "%Y-%m-%d")
        end_date = min(datetime.strptime(s["end_date"], "%Y-%m-%d"), horizon_dt)

        is_paused = bool(s.get("paused"))
        occ_status = "paused" if is_paused else "pending"
        curr = max(today, start_date)
        created = 0
        while curr <= end_date:
            date_str = curr.strftime("%Y-%m-%d")
            if curr.weekday() in days and date_str not in exceptions:
                # An exception day writes no row; a cancellation writes a
                # cancelled one. add_occurrence never overwrites a row.
                status = (CANCELLED_OCCURRENCE_STATUS
                          if (s["id"], date_str) in cancelled else occ_status)
                plan = closure_plan(s, (closures or {}).get(date_str),
                                    self.schools or {})
                if plan and plan["cancel"]:
                    status = CANCELLED_OCCURRENCE_STATUS
                starts, ends = self._utc_window(s, date_str)
                self.db.schedule.add_occurrence(
                    s["id"], date_str, starts, ends, status=status,
                    closed_rooms=encode_rooms(plan["closed_rooms"]) if plan else None,
                    closure_note=plan["note"] if plan else None,
                    closure_cancelled=bool(plan and plan["cancel"]),
                    outside_participant_expected=expects_outside_participant(s))
                created += 1
            curr += timedelta(days=1)
        return created

    def _utc_window(self, s, date_str):
        """The UTC instants this class runs at on `date_str`, from its local times."""
        starts, start_anomaly = parse_local(date_str, s["start_time"], self.tz)
        ends, end_anomaly = parse_local(date_str, s["end_time"], self.tz)
        if ends <= starts:
            # Only reachable across a DST transition.
            self.log(f"Scheduler: {s['name']!r} on {date_str} has a "
                     f"zero-or-negative window across a DST change; "
                     f"treating the end as the local time on the next tick")
        for label, anomaly in (("start", start_anomaly), ("end", end_anomaly)):
            if anomaly:
                detail = ("does not exist" if anomaly == NONEXISTENT
                          else "happens twice")
                self.log(f"Scheduler: {s['name']!r} on {date_str} — the local "
                         f"{label} time {detail} on this date (DST change); "
                         f"using {store_utc(starts if label == 'start' else ends)}")
        return store_utc(starts), store_utc(ends)

    def sync_vmrs(self, pexip_client, alert_fn=None):
        """Ensure every VMR that should exist on Pexip does, in bare and domain forms.

        Managed VMRs (`vmrs` rows) are created, alerted on if they vanish,
        and PATCHed back on drift; series aliases with no `vmrs` row are
        created as a safety net. Keyed on alias. Registered codecs dial
        `alias@<sip domain>`, so both forms are required.

        Returns the aliases known to exist after the pass, or None when that
        could not be established (readiness reads None as "unknown").
        """
        if not pexip_client:
            return None

        try:
            existing = pexip_client.get_conferences()
        except Exception as e:
            self.log(f"Scheduler: VMR reconciliation failed — could not list "
                     f"conferences on Pexip ({e})")
            self.db.fleet.record_event(SERVICE_EVENT_DEVICE, datetime.now().isoformat(),
                                       "vmr_reconciliation_failed", detail=str(e))
            if alert_fn:
                alert_fn("VMR Reconciliation Failed",
                         f"Could not read VMRs from the Pexip Management Node: {e}. "
                         f"Scheduled classes may have no room to dial into.")
            return None

        cfg = pexip_client.cfg
        domain = (cfg.sip_domain or "").strip()

        def alias_forms(alias):
            forms = [alias]
            if domain and "@" not in alias:
                forms.append(f"{alias}@{domain}")
            return forms

        by_alias = {}
        for conf in existing:
            for alias in conf.get("aliases") or []:
                value = alias.get("alias") if isinstance(alias, dict) else alias
                if value:
                    by_alias[str(value)] = conf

        default_host_view = cfg.default_host_view or ""
        guest_view = cfg.default_guest_view or ""

        if self._listing_lost_every_vmr(by_alias, alias_forms, alert_fn):
            return None

        managed = self._sync_managed_vmrs(pexip_client, by_alias, alias_forms,
                                          default_host_view, guest_view,
                                          alert_fn)

        wanted = {}
        for s in self.db.schedule.list_series():
            if s.get("paused"):
                continue
            alias = (s.get("vmr_alias") or "").strip()
            if alias and alias not in managed:
                # Per-series layout; the first series to claim an alias wins.
                wanted.setdefault(alias, (s["name"],
                                          (s.get("host_view") or "")
                                          or default_host_view))

        for alias, (name, host_view) in wanted.items():
            forms = alias_forms(alias)
            conf = next((by_alias[f] for f in forms if f in by_alias), None)

            if conf is None:
                try:
                    # Layout is applied at create time only, never PATCHed.
                    pexip_client.create_conference(
                        name, forms,
                        host_view=host_view or None,
                        guest_view=guest_view or None,
                        tag=vmr_tag_for())
                    for f in forms:
                        by_alias[f] = {"name": name}
                    self.log(f"Scheduler: provisioned VMR {'/'.join(forms)} "
                             f"for {name!r}")
                except Exception as e:
                    self.log(f"Scheduler: failed to provision VMR {alias} for {name!r} ({e})")
                    self.db.fleet.record_event(SERVICE_EVENT_DEVICE, datetime.now().isoformat(),
                                               "vmr_provisioning_failed",
                                               detail=f"alias={alias} series={name!r}: {e}")
                    if alert_fn:
                        alert_fn("VMR Provisioning Failed",
                                 f"Could not create VMR {alias} for {name!r} on Pexip: {e}")
                continue

            missing = [f for f in forms if f not in by_alias]
            if not missing:
                continue
            try:
                pexip_client.add_conference_aliases(conf, missing)
                for f in missing:
                    by_alias[f] = conf
                self.log(f"Scheduler: added alias(es) {'/'.join(missing)} to "
                         f"existing VMR for {name!r}")
            except Exception as e:
                self.log(f"Scheduler: failed to add alias(es) {'/'.join(missing)} "
                         f"for {name!r} ({e})")
                self.db.fleet.record_event(SERVICE_EVENT_DEVICE, datetime.now().isoformat(),
                                           "vmr_provisioning_failed",
                                           detail=f"alias={alias} series={name!r}: "
                                                  f"missing {missing}: {e}")
                if alert_fn:
                    alert_fn("VMR Provisioning Failed",
                             f"Could not add alias(es) {', '.join(missing)} for "
                             f"{name!r} on Pexip: {e}")

        return set(by_alias)

    def _listing_lost_every_vmr(self, by_alias, alias_forms, alert_fn):
        """True when a listing that succeeded holds none of the VMRs we have
        seen created, so this pass must change nothing.

        One room going missing is a deletion worth repairing. Every room at
        once is the listing, not the rooms: a node mid-upgrade, a restore in
        progress, or a release that reshaped `aliases`. Recreating then would
        fight the node, so it reads as "cannot tell" (readiness: unknown).
        """
        try:
            rows = self.db.schedule.list_vmrs()
        except Exception:                           # pragma: no cover
            return False
        created = [r for r in rows
                   if (r.get("alias") or "").strip()
                   and r.get("provision_state") == "created"]
        if len(created) < VMR_MASS_MISSING_MIN:
            return False
        for row in created:
            if any(f in by_alias for f in alias_forms(row["alias"].strip())):
                return False
        detail = (f"Pexip listed {len(by_alias)} alias(es) but none of the "
                  f"{len(created)} VMRs DL Sentinel created")
        self.log(f"Scheduler: VMR reconciliation skipped — {detail}; "
                 f"nothing was recreated")
        self.db.fleet.record_event(SERVICE_EVENT_DEVICE,
                                   datetime.now().isoformat(),
                                   "vmr_reconciliation_failed", detail=detail)
        if alert_fn:
            alert_fn("VMR Reconciliation Skipped",
                     f"{detail}. That looks like the Management Node's "
                     f"listing, not real deletions, so DL Sentinel recreated "
                     f"nothing. Check the node (an upgrade or restore in "
                     f"progress?) and run the Pexip smoke check.")
        return True

    def _sync_managed_vmrs(self, pexip_client, by_alias, alias_forms,
                           default_host_view, default_guest_view, alert_fn):
        """Reconcile the `vmrs` table against Pexip, updating `by_alias`.

        Returns every active managed alias, including failed ones, so the
        unmanaged pass does not retry them.
        """
        try:
            rows = self.db.schedule.list_vmrs()
        except Exception as e:                      # pragma: no cover
            self.log(f"Scheduler: could not read managed VMRs ({e})")
            return set()

        handled = set()
        for vmr in rows:
            alias = (vmr.get("alias") or "").strip()
            if not alias:
                continue
            handled.add(alias)
            forms = alias_forms(alias)
            conf = next((by_alias[f] for f in forms if f in by_alias), None)
            name = vmr.get("name") or alias
            host_view = (vmr.get("host_view") or "") or default_host_view
            guest_view = (vmr.get("guest_view") or "") or default_guest_view

            if conf is None:
                if vmr.get("provision_state") == "created":
                    # Deleted on Pexip since last seen: alert, then recreate.
                    self.log(f"Scheduler: managed VMR {alias} ({name!r}) has "
                             f"vanished from Pexip; recreating")
                    self.db.fleet.record_event(
                        SERVICE_EVENT_DEVICE, datetime.now().isoformat(),
                        "vmr_missing", detail=f"alias={alias} name={name!r}")
                    if alert_fn:
                        alert_fn("Managed VMR Missing",
                                 f"VMR {alias} ({name!r}) is no longer on the "
                                 f"Pexip Management Node. DL Sentinel is "
                                 f"recreating it.")
                self._create_managed(pexip_client, vmr, name, forms,
                                     host_view, guest_view, by_alias, alert_fn)
                continue

            missing = [f for f in forms if f not in by_alias]
            if missing:
                try:
                    pexip_client.add_conference_aliases(conf, missing)
                    for f in missing:
                        by_alias[f] = conf
                    self.log(f"Scheduler: added alias(es) {'/'.join(missing)} "
                             f"to managed VMR {name!r}")
                except Exception as e:
                    self._provision_failed(vmr, alias, name, e, alert_fn,
                                           what=f"add alias(es) {missing}")
                    continue

            self.db.schedule.set_vmr_provision_state(vmr["id"], "created",
                                                     conference_id=conf.get("id"))
            self._apply_drift(pexip_client, vmr, conf, name)

        return handled

    def _create_managed(self, pexip_client, vmr, name, forms, host_view,
                        guest_view, by_alias, alert_fn):
        try:
            payload = pexip_client.create_conference(
                name, forms,
                pin=vmr.get("pin") or None,
                host_view=host_view or None,
                guest_view=guest_view or None,
                tag=vmr_tag_for(vmr.get("id")))
            conf = {"name": name, "id": (payload or {}).get("id")
                    if isinstance(payload, dict) else None}
            for f in forms:
                by_alias[f] = conf
            self.db.schedule.set_vmr_provision_state(vmr["id"], "created",
                                                     conference_id=conf["id"])
            self.log(f"Scheduler: provisioned managed VMR "
                     f"{'/'.join(forms)} for {name!r}")
        except Exception as e:
            self._provision_failed(vmr, vmr.get("alias"), name, e, alert_fn,
                                   what="create")

    def _provision_failed(self, vmr, alias, name, exc, alert_fn, what):
        self.log(f"Scheduler: failed to {what} managed VMR {alias} "
                 f"for {name!r} ({exc})")
        self.db.schedule.set_vmr_provision_state(vmr["id"], "error", error=str(exc))
        self.db.fleet.record_event(SERVICE_EVENT_DEVICE, datetime.now().isoformat(),
                                   "vmr_provisioning_failed",
                                   detail=f"alias={alias} vmr={name!r}: {exc}")
        if alert_fn:
            alert_fn("VMR Provisioning Failed",
                     f"Could not {what} VMR {alias} ({name!r}) on Pexip: {exc}")

    def _apply_drift(self, pexip_client, vmr, conf, name):
        """PATCH a managed VMR back to its `vmrs` row (UI edits and drift alike).

        Only a layout set on the row is enforced. A blank one says nothing:
        Pexip reports its own default for it, and neither that nor a layout
        set by hand is drift. A blank PIN does mean no PIN, so it is enforced.
        """
        conf_id = conf.get("id")
        if conf_id is None:
            return
        changes = {}
        if (conf.get("name") or "") != name:
            changes["name"] = name
        pin = vmr.get("pin") or None
        if (conf.get("pin") or None) != pin:
            changes["pin"] = pin
        for key in ("host_view", "guest_view"):
            want = vmr.get(key)
            if want and conf.get(key) != want:
                changes[key] = want
        if not changes:
            return
        try:
            pexip_client.update_conference(conf_id, **changes)
            self.log(f"Scheduler: updated VMR {vmr.get('alias')} "
                     f"({', '.join(sorted(changes))})")
        except Exception as e:
            # Not an alert: the room is still dialable.
            self.log(f"Scheduler: could not update VMR "
                     f"{vmr.get('alias')} on Pexip ({e})")
