"""Zoom meetings (#372): create a room-safe meeting under a teacher's
account, and read one back. The logic is sentinel/zoom_meetings.py; this is
its HTTP face. create_app puts one ZoomMeetings in app.extensions, so its
client's hour-long token is reused across requests."""

from flask import Blueprint, abort, current_app, jsonify

from ..auth import bearer_allowed
from ..zoom import ZoomError, ZoomNotFound, ZoomRateLimited
from ..zoom_meetings import MeetingRequestError, ZoomNotConfigured
from .common import current_service, json_body

bp = Blueprint("zoom", __name__)


def _meetings():
    return current_app.extensions["zoom_meetings"]


def _zoom_call(fn, *args):
    """Run a Zoom meeting call, mapping its failures to HTTP: bad input or
    an ineligible host is a 400, Zoom saying no a 502 carrying Zoom's code
    and message, a rate limit stays a 429."""
    try:
        return fn(*args)
    except MeetingRequestError as e:
        abort(400, description=str(e))
    except ZoomNotConfigured as e:
        abort(503, description=str(e))
    except ZoomNotFound as e:
        abort(404, description=f"Not on our Zoom account: {e}")
    except ZoomRateLimited as e:
        abort(429, description=f"Zoom rate limit; retry in "
                               f"{e.retry_after_sec}s. {e}")
    except ZoomError as e:
        abort(502, description=f"Zoom: {e}")


@bp.post("/api/zoom/meetings")
@bearer_allowed
def api_post_zoom_meeting():
    """Create a room-safe Zoom meeting under a licensed host. Body:
    host_email, topic, and date + start_time + end_time or recurring: true.
    Returns the CRC string, the join link and the settings Zoom applied,
    with a warning for each it did not apply as asked."""
    view = _zoom_call(_meetings().create, json_body())
    current_service().log(
        f"Zoom: created meeting {view['meeting_id']} for {view['host_email']}"
        + (f" with {len(view['warnings'])} warning(s)"
           if view["warnings"] else ""))
    return jsonify(view), 201


@bp.get("/api/zoom/meetings/<meeting_id>")
def api_get_zoom_meeting(meeting_id):
    """A meeting on our Zoom account, in the create's shape, warnings
    included."""
    return jsonify(_zoom_call(_meetings().get, meeting_id))
