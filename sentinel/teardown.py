"""Ending a class: the one teardown path shared by the scheduler and the web layer."""

from datetime import datetime, timezone

from .constants import SESSION_ACTIVE, SESSION_PARTIAL


def teardown_participants(db, session_id, fallback):
    """Room names to hang up, from the call log in preference to the series row."""
    if session_id is not None:
        legs = db.calls.session_legs(session_id)
        if legs:
            # External sites have no codec; the conference disconnect ends them.
            return [leg["device_name"] for leg in legs
                    if not leg.get("external_destination")]
    return fallback


def teardown_destination(db, occ, session_id):
    """The destination this class actually dialled, preferring the call log."""
    if session_id is not None:
        session = db.calls.session_for_occurrence(occ["occurrence_id"])
        if session:
            return session["destination"]
    return occ["vmr_alias"]


def end_occurrence(db, orchestrator, occ, *, participants=None,
                   alert_fn=None, log_fn=None, reason="Scheduler"):
    """Hang the class up; return [(device_name, error)] for unconfirmed legs.
    `alert_fn=None` records teardown_failed events without alerting."""
    with orchestrator.operation(), orchestrator.occurrence_command(occ["occurrence_id"]):
        # A transport transition may have replaced the session while this
        # End request waited. End the current owner, never its stale snapshot.
        current = db.calls.occurrence_detail(occ["occurrence_id"]) or occ
        if current.get("ended_at"):
            return []
        return _end_occurrence(db, orchestrator, current, participants=participants,
                               alert_fn=alert_fn, log_fn=log_fn, reason=reason)


def _end_occurrence(db, orchestrator, occ, *, participants, alert_fn, log_fn, reason):
    occ_id = occ["occurrence_id"]
    session_id = occ["session_id"]
    log = log_fn or (lambda msg: None)
    failures = []
    logged_session = db.calls.session_for_occurrence(occ_id)
    # End class and the stale sweep can run before the next scheduler
    # reconciliation. Keep recovered failures successful but not clean.
    state = (orchestrator.session_state(session_id) if session_id is not None else None)
    if state is None and logged_session is not None:
        state = logged_session["state"]
    recovered = (occ["status"] == "failed" and not occ.get("ended_at")
                 and state in (SESSION_ACTIVE, SESSION_PARTIAL))

    if session_id is not None and orchestrator.has_session(session_id):
        try:
            failures = orchestrator.teardown(session_id)
        except Exception as e:
            failures = [(name, str(e)) for name in
                        (teardown_participants(db, session_id,
                                               participants) or [])]
    elif session_id is None and logged_session is None:
        # No call was ever placed. A CallId-less Disconnect here would be a
        # DisconnectAll on rooms that may be in an unrelated call.
        log(f"{reason}: occurrence {occ_id} never placed a call; "
            f"nothing to disconnect")
    else:
        # The session died with a previous process: tear down from the call
        # log, since the series row may have been edited since the class fired.
        log(f"{reason}: no live session for occurrence {occ_id}; "
            f"forcing teardown from persisted state")
        logged_id = session_id
        if logged_id is None and logged_session is not None:
            logged_id = logged_session["id"]
        rooms = teardown_participants(db, logged_id, participants) or []
        destination = teardown_destination(db, occ, logged_id)
        # Pass the kind frozen at dial time; the destination string alone
        # cannot tell a partner bridge from one of ours.
        persisted = db.calls.session_detail(logged_id) if logged_id is not None else None
        if persisted is not None:
            failures = orchestrator.teardown_persisted(persisted)
        else:
            failures = orchestrator.force_disconnect(
                rooms, destination,
                destination_kind=(logged_session or {}).get("destination_kind"))

    # Degraded and failed keep their status as the durable outcome, so
    # ended_at, not status, is what retires the row from the live set.
    new_status = ("degraded" if recovered else "completed" if occ["status"] == "active"
                  else "failed" if occ["status"] == "starting" else occ["status"])
    db.schedule.update_occurrence_status(occ_id, new_status,
                                         ended_at=datetime.now(timezone.utc).isoformat())

    if failures:
        now_iso = datetime.now().isoformat()
        for name, err in failures:
            db.fleet.record_event(name, now_iso, "teardown_failed", detail=err)
        joined = "; ".join(f"{name}: {err}" for name, err in failures)
        if alert_fn:
            alert_fn("Auto-Disconnect Failed",
                     f"{occ['name']} ({occ['date']}): could not confirm "
                     f"teardown of {joined}. Check the rooms are off air.")
    else:
        log(f"{reason}: Disconnected occurrence {occ_id} "
            f"(Session {session_id})")
    return failures
