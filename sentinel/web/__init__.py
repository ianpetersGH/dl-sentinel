"""Flask web layer: the authenticated dashboard and JSON API over
SentinelService, one blueprint per area.

`auth` (sentinel/auth.py) holds the login and the default-deny gate; a view
admits the bearer token to its writes with `@bearer_allowed`.
"""

from flask import Flask, abort, jsonify, request

from ..auth import LoginThrottle, SAFE_METHODS, auth_blueprint
from ..config import require_web_config
from ..service import SentinelService
from ..zoom_meetings import ZoomMeetings
from ..zoom_migration import ZoomMigration
from . import (agent, board, config_change, configs, destinations, fleet,
               imports, nav, reports, schedule, upgrade, zoom, zoom_migration)
from .limits import (MAX_FORM_PARTS, MAX_ORDINARY_BODY, MAX_REQUEST_BODY,
                     MAX_REQUEST_HEADERS)

__all__ = ["SAFE_METHODS", "create_app", "run_server"]

BLUEPRINTS = (auth_blueprint, nav.bp, fleet.bp, board.bp, schedule.bp,
              destinations.bp, imports.bp, agent.bp, reports.bp, zoom.bp,
              configs.bp, upgrade.bp, config_change.bp, zoom_migration.bp)


def create_app(service: SentinelService) -> Flask:
    web = require_web_config(getattr(service.config, "web", None))
    service._web_runtime = True
    # Named for the package so templates/ and static/ resolve from sentinel/.
    app = Flask("sentinel", static_folder="static", static_url_path="/static")
    app.config["SERVICE"] = service
    app.extensions["login_throttle"] = LoginThrottle()
    # Zoom meeting scheduling (#372): one per app, so the client's token is
    # reused across requests.
    app.extensions["zoom_meetings"] = ZoomMeetings(service.config)
    if hasattr(service, "db"):
        app.extensions["zoom_migration"] = ZoomMigration(
            service.db, service.config, app.extensions["zoom_meetings"], getattr(service, "trigger_materialize", None))
    # Configured secret key so browser sessions survive a service restart.
    app.secret_key = web.secret_key
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_REQUEST_BODY,
        MAX_FORM_MEMORY_SIZE=MAX_ORDINARY_BODY,
        MAX_FORM_PARTS=MAX_FORM_PARTS,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        # Plain HTTP on a trusted LAN; Secure would break login there.
        SESSION_COOKIE_SECURE=False,
    )

    @app.before_request
    def body_limit():
        if request.path != "/api/admin/upgrade/stage":
            request.max_content_length = MAX_ORDINARY_BODY
            if (request.content_length or 0) > MAX_ORDINARY_BODY:
                abort(413, description="Request body exceeds the ordinary request limit.")

    # Every error is {"description": ...}.
    @app.errorhandler(400)
    @app.errorhandler(401)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(413)
    # Zoom meeting scheduling: a rate limit, Zoom saying no, no credentials.
    @app.errorhandler(429)
    @app.errorhandler(502)
    @app.errorhandler(503)
    def json_error(err):
        return jsonify({"description": err.description}), err.code

    @app.errorhandler(500)
    def server_error(err):
        """A fault in the server, not the request: logged by Flask, and on
        the API answered in the same shape, naming the cause."""
        if not request.path.startswith("/api/"):
            return err
        return jsonify({"description": "Server error. Check the server log."}), 500

    # Imported here: the tutoring routes share web.common's upload helpers.
    from ..closings.routes import closings_blueprint
    from ..tutoring.routes import tutoring_blueprint
    for blueprint in (*BLUEPRINTS, tutoring_blueprint, closings_blueprint):
        app.register_blueprint(blueprint)
    # Push hooks (Pexip event sink, codec HttpFeedback) are not implemented;
    # token-gate them when they are.
    return app


def run_server(service: SentinelService, host: str, port: int, sock=None):
    """Serve the app with waitress, or Flask's server if it is missing.

    `sock` is the listening socket `app.claim_port` took before the service
    was built. Serving on it means the port is never let go between that
    claim and the server: waitress binding its own would set SO_REUSEADDR,
    which on Windows lets a second process bind the same port."""
    app = create_app(service)
    # The upgrade request names this port, so the updater stops, checks
    # and health-gates the service where it actually listens (#583 C3).
    app.config["SERVICE_PORT"] = port
    try:
        from waitress import serve
    except ImportError:
        # Developer fallback only: the package always ships waitress.
        # Flask's server binds its own socket, so the claim is released.
        if sock is not None:
            sock.close()
        app.run(host=host, port=port, threaded=True)
        return
    if sock is None:
        serve(app, host=host, port=port, max_request_body_size=MAX_REQUEST_BODY,
              max_request_header_size=MAX_REQUEST_HEADERS)
    else:
        serve(app, sockets=[sock], max_request_body_size=MAX_REQUEST_BODY,
              max_request_header_size=MAX_REQUEST_HEADERS)
