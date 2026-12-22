"""Config reload: re-read sentinel_config.json into a running service.

Validates first, then mutates the service's shared SentinelConfig in place
under its locks, keeps per-device runtime state by name, and rewires what a
changed setting needs (the Pexip client and background threads). Timezone
and the web session signer remain effective until a deliberate restart.
"""

from datetime import datetime
from pathlib import Path

from .config import load_config, require_web_config
from .constants import CONFIG_PATH, SERVICE_EVENT_DEVICE, STATUS_PAUSED
from .status import DeviceState

# What a config reload compares. Listed, not derived, so each new field is a
# decision about whether a live reload can apply it.
_SETTING_FIELDS = ("poll_interval_sec", "school_hours", "timezone",
                   "scheduling_enabled", "dial_direction",
                   "schedule_day_start", "schedule_day_end")
_DEVICE_FIELDS = ("school", "ip", "port", "protocol", "username", "password",
                  "sip_uri", "type", "monitor", "auto_answer",
                  "mute_on_connect")
_PEXIP_FIELDS = ("address", "username", "password", "verify_tls",
                 "system_location", "sip_domain",
                 "default_host_view", "default_guest_view")
# The monitor reads config.tutoring every tick; only `enabled` needs the
# thread started or stopped.
_TUTORING_FIELDS = ("enabled", "lead_minutes", "poll_interval_sec",
                    "late_start_grace_min", "report_delay_min",
                    "report_retry_min", "report_cutoff_min",
                    "early_end_grace_min", "min_together_pct")
# The far-end check reads config.far_end every tick; only `enabled` needs
# the thread started or stopped.
_FAR_END_FIELDS = ("enabled", "poll_interval_sec", "first_check_sec",
                   "alert_after_min")
# The closings watcher reads config.closings every pass; only `mode` needs
# the thread started or stopped.
_CLOSINGS_FIELDS = ("mode", "poll_interval_sec", "morning_interval_sec",
                    "parentsquare_interval_sec", "request_timeout_sec",
                    "decision_deadline", "delay_base_time", "names",
                    "harmless_qualifiers")

# Changes remain on disk while these effective values stay unchanged.
# Flask takes its signer once. Scheduler/local-day bookkeeping keeps its zone
# for a whole service lifetime; stored UTC bookings are never silently retimed.
RESTART_ONLY = ("web.secret_key", "timezone")


def restart_only_changes(old_raw, new_raw):
    """The RESTART_ONLY paths whose value differs between two raw config
    dicts (sentinel_config.json as parsed): what a reload cannot apply."""
    def get(data, path):
        for part in path.split("."):
            if not isinstance(data, dict):
                return None
            data = data.get(part)
        return data
    return [path for path in RESTART_ONLY
            if get(old_raw, path) != get(new_raw, path)]


def _block_changed(old, new, fields):
    """Did an optional nested config block change? Adding or removing it
    counts."""
    if (old is None) != (new is None):
        return True
    if old is None:
        return False
    return any(getattr(old, f) != getattr(new, f) for f in fields)


def reload_config(service, path=None):
    """Serialize file writers and lifecycle changes before reading from disk."""
    with service._lifecycle_lock, service._config_write_lock:
        return _reload_config(service, path)


def _reload_config(service, path=None):
    """Re-read sentinel_config.json into the running service.

    Validates first (ConfigError leaves the service untouched), then
    mutates the shared SentinelConfig in place so every component sees
    the change. Runtime state survives for devices that still exist,
    keyed by name: a rename is a delete plus an add. Returns a summary
    of what changed.
    """
    path = Path(path) if path is not None else (service.config.raw_path or CONFIG_PATH)
    new = load_config(path)
    if service._web_runtime:
        require_web_config(new.web, action="reload")

    old = service.config
    needs_restart = []
    if old.timezone != new.timezone:
        needs_restart.append("timezone")
        new.timezone = old.timezone
    if service._web_runtime and old.web.secret_key != new.web.secret_key:
        needs_restart.append("web.secret_key")
        new.web.secret_key = old.web.secret_key
    old_devices = {d.name: d for d in old.devices}
    new_devices = {d.name: d for d in new.devices}

    # A pause that never reached disk is the operator's latest word.
    for name in service._monitor_unpersisted & set(new_devices) & set(old_devices):
        new_devices[name].monitor = old_devices[name].monitor

    new_devices = {name: old_devices[name] if old_devices.get(name) == dev else dev
                   for name, dev in new_devices.items()}
    new.devices = [new_devices[d.name] for d in new.devices]

    added = sorted(set(new_devices) - set(old_devices))
    removed = sorted(set(old_devices) - set(new_devices))
    surviving = sorted(set(new_devices) & set(old_devices))
    changed = []
    for name in surviving:
        fields = [f for f in _DEVICE_FIELDS
                  if getattr(old_devices[name], f) != getattr(new_devices[name], f)]
        if fields:
            # Field names only, never values (passwords).
            changed.append({"name": name, "fields": fields})

    settings = [f for f in _SETTING_FIELDS
                if getattr(old, f) != getattr(new, f)]
    if old.display_names != new.display_names:
        settings.append("display_names")
    pexip_changed = _block_changed(old.pexip, new.pexip, _PEXIP_FIELDS)
    if pexip_changed:
        settings.append("pexip")
    tutoring_changed = _block_changed(old.tutoring, new.tutoring,
                                      _TUTORING_FIELDS)
    if tutoring_changed:
        settings.append("tutoring")
    far_end_changed = _block_changed(old.far_end, new.far_end,
                                     _FAR_END_FIELDS)
    if far_end_changed:
        settings.append("far_end")
    closings_changed = _block_changed(old.closings, new.closings,
                                      _CLOSINGS_FIELDS)
    if closings_changed:
        settings.append("closings")
    # The monitor reads config.zoom every tick and rebuilds its client
    # when the credentials change; nothing to restart.
    zoom_changed = old.zoom != new.zoom
    if zoom_changed:
        settings.append("zoom")
    if old.web != new.web:
        settings.append("web")
    # Read per request by the upgrade routes (#551); nothing to restart.
    if old.upgrade != new.upgrade:
        settings.append("upgrade")
    if old.fallback != new.fallback:
        settings.append("fallback")
    # Read per use by the feedback repair, drift and status; nothing to restart.
    if old.http_feedback != new.http_feedback:
        settings.append("http_feedback")
    if old.fleet_policy != new.fleet_policy:
        settings.append("fleet_policy")
    # The status watcher reads config.zoom_status every pass; only
    # `enabled` needs the thread started or stopped.
    if old.zoom_status != new.zoom_status:
        settings.append("zoom_status")
    # Read per request by the schedule page and API.
    if old.connection_types != new.connection_types:
        settings.append("connection_types")
    settings.sort()

    client = service.orchestrator.pexip
    if pexip_changed:
        client = None
        if new.pexip is not None:
            from .pexip import PexipClient
            client = PexipClient(new.pexip)
    # Prepare before publication: construction/validation errors leave the
    # current generation untouched. The writer lock also covers disk reads.
    now = datetime.now()
    override = service._stored_override(new)
    file_direction = new.dial_direction
    new.dial_direction = override or file_direction
    with service._pipeline_lock, service._state_lock:
        # Keep references held by components, publish the field dictionary in
        # one step, and expose coherent multi-field copies via runtime_snapshot.
        old.__dict__ = vars(new).copy()
        service._file_dial_direction = file_direction
        service._effective_override = override
        service.orchestrator.pexip = client
        service._config_generation += 1
        service._baseline_sip.clear()
        for name in removed:
            service._latest.pop(name, None)
            service.engine.states.pop(name, None)
            service._stacked_rooms.pop(name, None)
            service._monitor_unpersisted.discard(name)
        for name in added:
            service._latest[name] = service._base_row(new_devices[name])
            service.engine.states.setdefault(name, DeviceState())
        for name in surviving:
            dev = new_devices[name]
            row = service._latest.get(name)
            if row is None:
                service._latest[name] = service._base_row(dev)
                continue
            row.update({"school": dev.school, "ip": dev.ip,
                        "port": dev.port, "sip_uri": dev.sip_uri,
                        "type": dev.type, "monitor": dev.monitor})
            if not dev.monitor and row["status"] != STATUS_PAUSED:
                # As for an API pause: show PAUSED now.
                row.update({"status": STATUS_PAUSED,
                            "warn_reason": None, "call_info": None})
        service.config_loaded_at = now
        service._needs_restart = sorted(needs_restart)
        if pexip_changed:
            service._registered_aliases = None
            service._registered_aliases_at = None
            service._known_vmr_aliases = None
            service.scheduler_thread.known_vmr_aliases = None
        # Readiness belongs to this fleet/node generation. A new pass rechecks
        # it; materialized UTC instants are never retimed by a config reload.
        if pexip_changed or added or removed or changed:
            service.scheduler_thread._readiness_checked.clear()
            service.scheduler_thread.trigger_materialize()
        # Protocol fallback and baseline lookup answers must not survive a
        # credential/address change. Replace the cache so old in-flight reads
        # cannot publish back into the current generation's cache.
        if added or removed or changed:
            service.client.invalidate_protocol_cache()

    if far_end_changed or zoom_changed:
        service.far_end_monitor.invalidate_evidence()

    lifecycle_warnings = []
    if service._started:
        # Reconcile even on a no-op reload: a failed start or a timed-out stop
        # is retryable without pretending the requested state is already true.
        for label, enabled, loop in (
                ("Scheduler", new.scheduling_enabled, service.scheduler_thread),
                ("Tutoring", new.tutoring.enabled, service.tutoring_monitor),
                ("Far-end", new.far_end.enabled, service.far_end_monitor),
                ("Closings", new.closings.mode == "shadow", service.closings_watcher),
                ("Zoom status", new.zoom_status.enabled, service.zoom_status_watcher)):
            try:
                outcome = loop.start() if enabled else loop.stop()
                if outcome is False and (not enabled or loop._stop_event.is_set()):
                    detail = ("restart is queued after its workers exit."
                              if enabled else "waiting for its workers to exit.")
                    lifecycle_warnings.append(f"{label} is still stopping; {detail}")
            except Exception as exc:
                lifecycle_warnings.append(
                    f"{label} could not {'start' if enabled else 'stop'} "
                    f"({type(exc).__name__}); retry reload or restart the service.")

    summary = {
        "needs_restart": sorted(needs_restart),
        "generation": service._config_generation,
        "reloaded_at": now.isoformat(),
        "config_path": str(path),
        "devices": len(new.devices),
        "added": added,
        "removed": removed,
        "changed": changed,
        "settings_changed": settings,
        "warnings": list(new.warnings) + lifecycle_warnings,
    }
    detail = (f"devices={len(new.devices)} added={len(added)} "
              f"removed={len(removed)} changed={len(changed)} "
              f"settings={','.join(settings) or 'none'}")
    # A durable row, so later state changes have a visible cause.
    service.db.fleet.record_event(SERVICE_EVENT_DEVICE, now.isoformat(),
                               "config_reload", detail=detail)
    service.log(f"Config reloaded from {path}: {detail}")
    # A removed room is never polled again, so close its alerts here.
    # "recovered", since nobody acked them.
    for name in removed:
        resolved = service.db.alerts.resolve_device_alerts(name, how="recovered")
        if resolved:
            service.log(f"Alerts: {resolved} open alert(s) for {name} "
                     f"auto-resolved (removed from config)")
    for warning in summary["warnings"]:
        service.log(f"Config warning: {warning}")
    return summary
