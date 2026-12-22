"""External watchdog for DL Sentinel, run from Task Scheduler.

    python tools\\watchdog.py --url http://127.0.0.1:8090/healthz

Exits 0 when healthy and 1 when not, so the scheduler restarts the service.
Alerts are written straight into the service's database and are
edge-triggered (state in watchdog_state.json): one after --failures
consecutive failures, reminders every --remind-minutes, one on recovery.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from sentinel.constants import (                          # noqa: E402
    CONFIG_PATH,
    SERVICE_EVENT_DEVICE,
    USER_AGENT,
)
from sentinel.db import DB                                # noqa: E402
from sentinel.http import call                            # noqa: E402

STATE_PATH = APP_DIR / "watchdog_state.json"
DEFAULT_URL = "http://127.0.0.1:8090/healthz"


def check(url, timeout):
    """(healthy, summary). A body we cannot read or parse is not healthy —
    something is answering on that port, but it is not this service."""
    try:
        _, _, raw = call("GET", url, headers={"User-Agent": USER_AGENT},
                         timeout=timeout)
        body = json.loads(raw.decode("utf-8"))
    except HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            return False, f"HTTP {e.code} from {url}"
        problems = body.get("problems") or [f"HTTP {e.code}"]
        return False, "; ".join(str(p) for p in problems)
    except URLError as e:
        return False, f"no response from {url}: {e.reason}"
    except OSError as e:
        return False, f"no response from {url}: {e}"
    except ValueError as e:
        return False, f"unreadable response from {url}: {e}"

    if not isinstance(body, dict):
        return False, f"unexpected response from {url}"
    if body.get("ok"):
        return True, "healthy"
    problems = body.get("problems") or ["reported not ok"]
    return False, "; ".join(str(p) for p in problems)


def read_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(path, state):
    try:
        path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"watchdog: could not write {path}: {e}", file=sys.stderr)


def decide(state, healthy, failures_before_alert, remind_minutes, now):
    """(alert_subject, alert_body_prefix, new_state): the edge-triggering."""
    streak = int(state.get("failure_streak", 0))
    last_alert = state.get("last_alert_at")

    if healthy:
        recovered = streak >= failures_before_alert and state.get("alerted")
        new = {"failure_streak": 0, "alerted": False, "last_alert_at": None,
               "last_check_at": now.isoformat(), "last_result": "healthy"}
        return ("DL Sentinel Recovered" if recovered else None,
                "The watchdog can reach DL Sentinel again.", new)

    streak += 1
    new = {"failure_streak": streak, "alerted": bool(state.get("alerted")),
           "last_alert_at": last_alert, "last_check_at": now.isoformat(),
           "last_result": "failed"}
    if streak < failures_before_alert:
        return None, "", new

    if state.get("alerted"):
        # Already told them. Remind, but only on the reminder cadence.
        due = True
        if last_alert:
            try:
                elapsed = (now - datetime.fromisoformat(last_alert)).total_seconds()
                due = elapsed >= remind_minutes * 60
            except (TypeError, ValueError):
                due = True
        if not due:
            return None, "", new
        subject = "DL Sentinel Still Down"
    else:
        subject = "DL Sentinel Is Down"

    new["alerted"] = True
    new["last_alert_at"] = now.isoformat()
    return subject, f"The watchdog has failed {streak} check(s) in a row.", new


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=DEFAULT_URL,
                        help=f"health endpoint (default {DEFAULT_URL})")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH,
                        help="accepted for backward compatibility with "
                             "existing Task Scheduler invocations; unused "
                             "now that alerting is in-app only")
    parser.add_argument("--state", type=Path, default=STATE_PATH,
                        help="where to remember whether we already alerted")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--failures", type=int, default=2,
                        help="consecutive failures before alerting (default 2)")
    parser.add_argument("--remind-minutes", type=int, default=60,
                        help="minimum gap between reminders (default 60)")
    parser.add_argument("--quiet", action="store_true",
                        help="print nothing when healthy")
    args = parser.parse_args(argv)

    now = datetime.now()
    healthy, summary = check(args.url, args.timeout)
    state = read_state(args.state)
    subject, prefix, new_state = decide(state, healthy, args.failures,
                                        args.remind_minutes, now)
    write_state(args.state, new_state)

    if not args.quiet or not healthy:
        stream = sys.stdout if healthy else sys.stderr
        print(f"{now.isoformat(timespec='seconds')} {args.url}: {summary}",
              file=stream)

    if subject:
        _record_watchdog_event(subject, summary, healthy)
    return 0 if healthy else 1


def _record_watchdog_event(subject, summary, healthy):
    """Record the watchdog event and its alert row in the service's database
    (WAL makes the cross-process write safe). A DB error never changes the
    exit code."""
    try:
        db = DB()
        try:
            db.fleet.record_event(SERVICE_EVENT_DEVICE, datetime.now().isoformat(),
                           "watchdog_alert", detail=f"{subject}: {summary}")
            db.alerts.insert_alert(datetime.now().isoformat(),
                                   "info" if healthy else "critical",
                                   subject, summary)
        finally:
            db.close()
    except Exception as e:
        print(f"watchdog: could not record event ({e})", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
