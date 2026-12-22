"""Alerting: school-hours gated and in-app only. Every alert is a log line
plus a durable row in the alerts table that feeds the dashboard panel."""

from datetime import datetime, timedelta

from .config import DeviceConfig, SentinelConfig
from .constants import (
    FETCH_FAILED_REASON,
    FLAP_REASON,
    SEV_CRITICAL,
    SEV_WARNING,
    STATUS_DOWN,
    STATUS_IN_CALL,
    STATUS_OK,
    STATUS_WARN,
)
from .farend import FAR_END_TITLES
from .stacked import STACKED_SEVERITY

ALERT_RERAISE_MIN = 60            # acked but still failing: re-raise, from the ack, school hours

class Alerter:
    def __init__(self, config: SentinelConfig, log_fn, db=None):
        self.config = config
        self.log_fn = log_fn
        self.db = db

    def notify(self, title, message, severity=SEV_WARNING,
               device_name=None, occurrence_id=None):
        """Raise an alert: a log line plus a durable row. `severity` ranks the
        panel; `device_name` / `occurrence_id` scope it (device scope enables
        auto-resolve on recovery). Unscoped is the default."""
        self.log_fn(f"ALERT: {title} — {message}")

        if self.db is not None:
            self.db.alerts.insert_alert(datetime.now().isoformat(), severity,
                                        title, message, device_name=device_name,
                                        occurrence_id=occurrence_id)

    def resolve_titled(self, device_name, titles, occurrence_id=None,
                       why="cleared"):
        """Auto-resolve one room's open alerts titled one of `titles` and
        raised for `occurrence_id` (None: outside a class). Returns how many
        closed. Used by stacked-call detectors; not school-hours gated."""
        if self.db is None:
            return 0
        ids = [a["id"] for a in self.db.alerts.active_alerts_for_device(device_name)
               if a["title"] in titles and a["occurrence_id"] == occurrence_id]
        resolved = self.db.alerts.resolve_alerts(ids, how="recovered")
        if resolved:
            self.log_fn(f"Alerts: {resolved} open alert(s) for "
                        f"{device_name} auto-resolved ({why})")
        return resolved

    def maybe_alert_transition(self, device: DeviceConfig, prev_status, new_status,
                               warn_reason, diagnostic_level=None):
        # Recovery resolves before the school-hours gate. Stacked-call and
        # Zoom far-end alerts stay open; their own detectors resolve them.
        if new_status in (STATUS_OK, STATUS_IN_CALL) and self.db is not None:
            ids = [a["id"] for a in self.db.alerts.active_alerts_for_device(device.name)
                   if a["title"] not in STACKED_SEVERITY
                   and a["title"] not in FAR_END_TITLES]
            resolved = self.db.alerts.resolve_alerts(ids, how="recovered")
            if resolved:
                self.log_fn(f"Alerts: {resolved} open alert(s) for "
                            f"{device.name} auto-resolved (recovered)")

        if not self.config.in_school_hours():
            return
        self._alert_for_state(device, prev_status, new_status, warn_reason,
                              diagnostic_level)

    def _alert_for_state(self, device, prev_status, new_status, warn_reason,
                         diagnostic_level, suffix=""):
        """Raise the one alert a move into `new_status` calls for, if any.
        Returns whether it raised. `suffix` is appended to the message."""
        # Any transition into DOWN alerts, not just OK->DOWN (WARN, IN_CALL
        # and the initial PAUSED reach DOWN too).
        if new_status == STATUS_DOWN and prev_status != STATUS_DOWN:
            self.notify("Device DOWN", f"{device.name} ({device.ip}) went down{suffix}",
                        severity=SEV_CRITICAL, device_name=device.name)
        elif (new_status == STATUS_WARN
              and (diagnostic_level or "").lower() == "error"):
            detail = (warn_reason if (warn_reason or "").startswith("codec diagnostics")
                      else "Error-level codec diagnostic")
            self.notify("Codec Diagnostic Error",
                        f"{device.name} ({device.ip}): {detail}{suffix}",
                        severity=SEV_WARNING, device_name=device.name)
        elif (new_status == STATUS_WARN
              and (warn_reason or "").startswith(FETCH_FAILED_REASON)):
            # Prefix match: the transport error is appended to the reason.
            self.notify("Codec Not Reporting",
                        f"{device.name} ({device.ip}) answers on TCP "
                        f"{device.port} but returns no status: {warn_reason}{suffix}",
                        severity=SEV_WARNING, device_name=device.name)
        elif new_status == STATUS_WARN and warn_reason == "unregistered":
            self.notify("Unregistered",
                        f"{device.name} ({device.ip}) is unregistered{suffix}",
                        severity=SEV_WARNING, device_name=device.name)
        elif (new_status == STATUS_WARN and prev_status != STATUS_WARN
              and warn_reason == FLAP_REASON):
            # A flapping room with a more specific reason alerts as that.
            # Same-status transitions are hysteresis, not a new event.
            self.notify("Flapping", f"{device.name} ({device.ip}) is flapping{suffix}",
                        severity=SEV_WARNING, device_name=device.name)
        else:
            return False
        return True

    def maybe_alert_missed(self, device: DeviceConfig, status, warn_reason,
                           failing_since, diagnostic_level=None):
        """Raise, in school hours, the alert a failure that began outside
        them never got. The transition gate drops an overnight failure for
        good: the room stays DOWN or WARN, so no later transition comes to
        alert it, and maybe_reraise only re-raises an acked alert. Runs every
        cycle; once any alert for this room is raised at or after
        `failing_since`, or one is open, this is quiet."""
        if status not in (STATUS_DOWN, STATUS_WARN) or failing_since is None:
            return
        if self.db is None or not self.config.in_school_hours():
            return
        if self.db.alerts.active_alerts_for_device(device.name):
            return
        last = self.db.alerts.last_alert_for_device(device.name)
        if last is not None and \
                datetime.fromisoformat(last["ts"]) >= failing_since:
            return
        since = failing_since.strftime("%Y-%m-%d %H:%M")
        self._alert_for_state(device, None, status, warn_reason,
                              diagnostic_level,
                              suffix=f" (failing since {since})")

    def maybe_reraise(self, device: DeviceConfig, status):
        """Re-raise for a device still failing long after its alert was acked
        (an ack is a snooze). Runs every cycle; the cooldown counts from the
        ack."""
        if status not in (STATUS_DOWN, STATUS_WARN):
            return
        if self.db is None:
            return
        if not self.config.in_school_hours():
            return
        last = self.db.alerts.last_alert_for_device(device.name)
        if last is None or last["resolved_at"] is None:
            # Never alerted, or already open: one open alert per device.
            return
        if last["resolved_how"] != "ack":
            return
        if datetime.now() - datetime.fromisoformat(last["resolved_at"]) \
                < timedelta(minutes=ALERT_RERAISE_MIN):
            return
        self.notify("Device still failing",
                    f"{device.name} ({device.ip}) is still {status} — "
                    f"alert re-raised after {ALERT_RERAISE_MIN} min "
                    f"(acked {last['resolved_at'][:16].replace('T', ' ')})",
                    severity=SEV_CRITICAL if status == STATUS_DOWN else SEV_WARNING,
                    device_name=device.name)
