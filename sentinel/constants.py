"""Paths, shared tuning constants and the shared vocabularies (status,
alert severity, call legs and sessions, dial direction, occurrence status).

Network safety: TCP connect (never ICMP), one port per device, short
timeouts, a 4-worker cap, and only devices in sentinel_config.json.
"""

from pathlib import Path

from . import __version__

# The deploy root: holds dl_sentinel.py, the sentinel/ package, config and DB.
APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = APP_DIR / "sentinel_config.json"
DB_PATH = APP_DIR / "sentinel_history.db"

USER_AGENT = f"DL-Sentinel/{__version__}"

MAX_NAME_LEN = 120
MAX_FIELD_LEN = MAX_NAME_LEN

# Separate alias bands, so an imported alias never collides with a typed one.
IMPORT_VMR_ALIAS_BASE = 700000
CLASS_VMR_ALIAS_BASE = 60000

CONNECT_TIMEOUT_SEC = 2
# Flap detection discounts its own transitions, or the flag would oscillate.
FLAP_REASON = "flapping"
FETCH_FAILED_REASON = "status fetch failed"  # TCP answered, no Status document
POLL_HISTORY_RETENTION_DAYS = 30

SEV_CRITICAL = "critical"
SEV_WARNING = "warning"
SEV_INFO = "info"
ALERT_RETENTION_DAYS = 30

# Device name for events about the service as a whole; never a real device.
SERVICE_EVENT_DEVICE = "__service__"

# Call legs and sessions, as the orchestrator runs them.
LEG_PENDING = "pending"
LEG_DIALING = "dialing"
LEG_RETRYING = "retrying"
LEG_CONNECTED = "connected"
LEG_FAILED = "failed"
LEG_DISCONNECTED = "disconnected"

SESSION_CONNECTING = "connecting"
SESSION_ACTIVE = "active"          # every leg connected
SESSION_PARTIAL = "partial"        # some legs connected, some failed
SESSION_FAILED = "failed"          # no leg connected
SESSION_DISCONNECTED = "disconnected"
# Teardown did not confirm every owned leg ended; retained for manual retry.
SESSION_DISCONNECT_FAILED = "disconnect_failed"

# A session that may still have a call up.
LIVE_SESSION_STATES = (SESSION_CONNECTING, SESSION_ACTIVE, SESSION_PARTIAL)
# A leg teardown is finished with.
TERMINAL_LEG_STATES = (LEG_DISCONNECTED, LEG_FAILED)

# Leg notes the reports classify by (shown on the board as written). A note
# starting NOTE_PEXIP_DIALOUT connected by Pexip dial-out; one containing
# NOTE_DROPPED or NOTE_RECOVERED left or came back mid-class.
NOTE_PEXIP_DIALOUT = "connected via Pexip dial-out"
NOTE_DROPPED = "dropped mid-class"
NOTE_RECOVERED = "recovered mid-class"

DIAL_ATTEMPTS = 2                 # total attempts per leg

SCHEDULER_TICK_SEC = 10

# Fallback layout list, used when the node's schema cannot be fetched and to
# validate config. Classes want the quad split, so host_view is always set.
PEXIP_LAYOUT_FALLBACK = (
    ("four_mains_zero_pips", "Quad split (2x2)"),
    ("one_main_zero_pips", "Full screen (1 large)"),
    ("one_main_seven_pips", "1 large + 7 small"),
    ("one_main_twentyone_pips", "1 large + 21 small"),
    ("two_mains_twentyone_pips", "2 large + 21 small"),
    ("five_mains_seven_pips", "5 large + 7 small"),
    ("nine_mains_zero_pips", "3x3 grid"),
    ("sixteen_mains_zero_pips", "4x4 grid"),
    ("twentyfive_mains_zero_pips", "5x5 grid"),
    ("one_main_thirtythree_pips", "1 large + 33 small"),
    ("ac_presentation_in_mix", "Adaptive composition"),
)

# pexip: Pexip dials the room's SIP URI. codec: the codec dials the VMR alias.
DIAL_DIRECTION_PEXIP = "pexip"
DIAL_DIRECTION_CODEC = "codec"
DIAL_DIRECTIONS = (DIAL_DIRECTION_PEXIP, DIAL_DIRECTION_CODEC)
DEFAULT_DIAL_DIRECTION = DIAL_DIRECTION_PEXIP

EXTENSION_CAP_SEC = 1800          # total Extend per occurrence, cumulative

# Occurrences the scheduler must still monitor and tear down. 'failed' is
# live: it keeps retrying until end_dt and still needs a teardown pass.
LIVE_OCCURRENCE_STATUSES = ("starting", "active", "degraded", "failed")
# Never deleted by a series edit, since the row is the handle on a call.
RETAINED_OCCURRENCE_STATUSES = ("pending",) + LIVE_OCCURRENCE_STATUSES
# In neither tuple: never dialled, never swept as missed.
CANCELLED_OCCURRENCE_STATUS = "cancelled"

BACKUP_DIR = APP_DIR / "backups"
REPORTS_DIR = APP_DIR / "reports"
# The committed codec config baselines the package ships (#131, #537).
CODEC_CONFIGS_DIR = APP_DIR / "codec_configs"
MAINTENANCE_TICK_SEC = 300

# Each long-running thread records a heartbeat per pass; /healthz goes
# non-200 when one is stale.
HEARTBEAT_SCHEDULER = "scheduler"
HEARTBEAT_POLLER = "poller"
HEARTBEAT_MAINTENANCE = "maintenance"

STATUS_OK = "OK"
STATUS_IN_CALL = "IN_CALL"
STATUS_WARN = "WARN"
STATUS_DOWN = "DOWN"
STATUS_PAUSED = "PAUSED"

# The statuses that mean the device answered; WARN counts as up.
UP_STATUSES = (STATUS_OK, STATUS_IN_CALL, STATUS_WARN)

STATUS_DOT = {
    STATUS_OK: "●",       # ●
    # A distinct shape: OK and IN_CALL share a luminance.
    STATUS_IN_CALL: "◉",  # ◉ (occupied)
    STATUS_WARN: "◐",     # ◐
    STATUS_DOWN: "✖",     # ✖
    STATUS_PAUSED: "○",   # ○
}

