"""The tab bar every page shares (templates/base.html, static/js/nav.js).

`TABS` is the one list of tabs, in their one order. A session sees the tabs
its Role permits, by the same check the request gate enforces, and
`/api/nav` returns a tab's badge counts only when that tab is shown. Every
signed-in role may poll it (sentinel/auth.py, ALWAYS_PERMITTED).
"""

from dataclasses import dataclass
from datetime import datetime

from flask import Blueprint, jsonify, session

from ..auth import api_permits, session_role
from ..constants import SESSION_PARTIAL
from ..timeutil import local_today
from ..tutoring.states import STATE_LIVE
from .common import current_service

bp = Blueprint("nav", __name__)


@dataclass(frozen=True)
class Tab:
    # The `page` a template sets, and the badge's key in nav.js.
    key: str
    label: str
    endpoint: str


TABS = (
    Tab("dashboard", "Dashboard", "fleet.dashboard"),
    Tab("board", "Class Board", "board.board_ui"),
    Tab("schedule", "Schedule", "schedule.schedule_ui"),
    Tab("reports", "Reports", "reports.reports_ui"),
    Tab("configs", "Configs", "configs.configs_ui"),
    Tab("tutoring", "Tutoring", "tutoring.tutoring_ui"),
)

# A page with no tab of its own lights its parent's.
PARENT_TAB = {"room": "dashboard"}
_TAB_API = {"dashboard": "fleet.api_status", "board": "board.api_board",
            "schedule": "schedule.api_get_series", "reports": "reports.api_report",
            "configs": "configs.api_codec_configs", "tutoring": "tutoring.api_sessions"}


def visible_tabs(role):
    """The tabs `role` may open; no role (signed out) sees none."""
    if role is None:
        return []
    return [tab for tab in TABS if role.permits(tab.endpoint)]


@bp.app_context_processor
def nav_context():
    return {"nav_tabs": visible_tabs(session_role(session)),
            "parent_tab": PARENT_TAB}


@bp.get("/api/nav")
def api_nav():
    """Badge counts restricted by browser permissions or bearer scopes."""
    service = current_service()
    role = session_role(session)
    shown = ({tab.key for tab in TABS if api_permits(_TAB_API[tab.key])} if role is None
             else {tab.key for tab in visible_tabs(role)})
    out = {"generated_at": datetime.now().isoformat()}
    if "dashboard" in shown:
        out["alerts"] = service.db.alerts.active_alert_counts()
    if "board" in shown:
        states = service.orchestrator.live_class_states()
        out["classes"] = {"live": len(states),
                          "partial": states.count(SESSION_PARTIAL)}
    if "tutoring" in shown:
        today = local_today(service.config.timezone)
        rows = service.tutoring_store.sessions_between(today, today)
        out["tutoring"] = {
            "live": sum(1 for r in rows if r["state"] == STATE_LIVE)}
    return jsonify(out)
