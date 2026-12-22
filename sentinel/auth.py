"""Who may reach what: web roles, the login, and the request gate.

A signed-in browser session is held to its role's endpoints (by name, never
URL prefix) and to CSRF on unsafe methods. A bearer token reads any API route
and writes only to views marked `@bearer_allowed`. HTML is session-only.
`auth_blueprint` carries the login and logout routes and installs the gate,
the template context (`csrf_token`, `username`, `build`) and `no-store`.
"""

import hmac
import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from urllib.parse import urlsplit

from flask import (Blueprint, abort, current_app, g, jsonify, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from .build import build_info
from .api_permissions import scopes_permit

ROLE_ADMIN = "admin"
ROLE_TUTORING = "tutoring"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_DUMMY_HASH = generate_password_hash("dummy-timing-check")

# Reachable with no session at all.
PUBLIC_ENDPOINTS = frozenset({"auth.login", "fleet.healthz", "static"})
# Every signed-in role: logging out, and the tab bar's badges, which answer
# each role for its own tabs only (sentinel/web/nav.py).
ALWAYS_PERMITTED = PUBLIC_ENDPOINTS | {"auth.logout", "auth.account", "nav.api_nav"}

TUTORING_PERMISSIONS = frozenset({
    "tutoring.view", "tutoring.create", "tutoring.edit", "tutoring.delete",
    "tutoring.export", "tutoring.settings",
})
_VIEW = frozenset({"tutoring.view"})
_IMPORT = _VIEW | {"tutoring.create", "tutoring.edit", "tutoring.delete"}
# An unlisted endpoint is denied, including future tutoring endpoints.
ENDPOINT_PERMISSIONS = {
    "tutoring.tutoring_ui": _VIEW,
    "tutoring.api_sessions": _VIEW,
    "tutoring.api_session": _VIEW,
    "tutoring.api_weeks": _VIEW,
    "tutoring.api_delete_week": _VIEW | {"tutoring.delete"},
    "tutoring.api_import_dry_run": _IMPORT,
    "tutoring.api_import_commit": _IMPORT,
}


@dataclass(frozen=True)
class Role:
    name: str
    # Where this role lands after login and where a refused page sends it.
    home: str
    blueprints: frozenset = frozenset()
    endpoints: frozenset = frozenset()
    everything: bool = False
    permissions: frozenset = frozenset()

    def permits(self, endpoint):
        """Whether this role may reach `endpoint`; None (no match) is refused."""
        if self.everything:
            return True
        if not endpoint:
            return False
        if endpoint in ALWAYS_PERMITTED or endpoint in self.endpoints:
            return True
        required = ENDPOINT_PERMISSIONS.get(endpoint)
        if required is not None:
            return required <= self.permissions
        blueprint, dot, _ = endpoint.rpartition(".")
        return bool(dot) and blueprint in self.blueprints


ROLES = {
    ROLE_ADMIN: Role(name=ROLE_ADMIN, home="fleet.dashboard", everything=True),
    ROLE_TUTORING: Role(name=ROLE_TUTORING, home="auth.account"),
}


def session_role(session):
    """The signed session's permissions; account validity is checked per request."""
    if session.get("authenticated") is not True:
        return None
    name = session.get("role")
    role = ROLES.get(name) if isinstance(name, str) else None
    if role is not None and not role.everything:
        permissions = session.get("permissions", ())
        if not isinstance(permissions, (list, tuple)) or not all(
                isinstance(p, str) for p in permissions):
            return None
        role = replace(role, permissions=frozenset(permissions))
        if role.permits("tutoring.tutoring_ui"):
            role = replace(role, home="tutoring.tutoring_ui")
    return role


def _equal(left, right):
    """Compare untrusted text without ASCII or malformed-Unicode exceptions."""
    return (isinstance(left, str) and isinstance(right, str)
            and hmac.compare_digest(left.encode("utf-8", "surrogatepass"),
                                    right.encode("utf-8", "surrogatepass")))


def _account_version(user):
    # A keyed fingerprint of the FULL credential version, never a password
    # hash (nor a prefix of it) exposed in the client-readable signed cookie.
    value = json.dumps([user.username, user.password_hash, user.role,
                        user.enabled, sorted(user.permissions)],
                       ensure_ascii=True, separators=(",", ":"))
    key = current_app.secret_key
    key = key.encode("utf-8") if isinstance(key, str) else key
    return hmac.new(key, value.encode("ascii"), hashlib.sha256).hexdigest()


def session_values(user, now=None):
    """Create a current session, also used by the isolated UI sandbox."""
    now = time.time() if now is None else now
    return {"authenticated": True, "username": user.username,
            "role": user.role, "permissions": sorted(user.permissions),
            "account_version": _account_version(user),
            "issued_at": now, "last_seen": now,
            "csrf_token": secrets.token_urlsafe(32)}


def _current_session():
    """Revoke legacy, expired, deleted, disabled, or changed accounts now."""
    if session.get("authenticated") is not True:
        return None
    web = _web_config()
    user = next((u for u in web.users
                 if _equal(u.username, session.get("username"))), None) if web else None
    now = time.time()
    issued, seen = session.get("issued_at"), session.get("last_seen")
    times_valid = (type(issued) in (int, float) and type(seen) in (int, float)
                   and 0 <= now - issued < web.session_max_age_sec
                   and 0 <= now - seen < web.session_idle_sec) if web else False
    role = session_role(session)
    if (user is None or not user.enabled or role is None or not times_valid
            or not _equal(session.get("account_version"), _account_version(user))):
        g.audit_actor = user.username if user is not None else "session"
        g.audit_action, g.audit_outcome = "session", "revoked"
        session.clear()
        return None
    session["last_seen"] = now
    g.audit_actor = user.username
    return role


class LoginThrottle:
    """Bounded per-source rolling windows; no attacker-provided usernames kept.

    The immediate peer is authoritative, never X-Forwarded-For. Evicting a
    full table refuses a new source until one expires, rather than allowing
    address churn to clear another source's throttle.
    """
    def __init__(self, limit=10, window=300, capacity=1024, clock=time.monotonic):
        self.limit, self.window, self.capacity = limit, window, capacity
        self.clock, self.entries, self.lock = clock, OrderedDict(), threading.Lock()

    def admit(self, source):
        now = self.clock()
        with self.lock:
            for key in list(self.entries):
                if now - self.entries[key][0] >= self.window:
                    del self.entries[key]
            entry = self.entries.get(source)
            if entry is None:
                if len(self.entries) >= self.capacity:
                    return False
                entry = [now, 0]
                self.entries[source] = entry
            if entry[1] >= self.limit:
                return False
            entry[1] += 1
            return True


def _audit(response):
    """Durable actor/action/outcome only, no request body, URL or credentials."""
    action = getattr(g, "audit_action", None)
    actor = getattr(g, "audit_actor", None)
    if _deploy_signed(request.endpoint) and response.status_code < 400:
        actor = "deploy"
    if action is None and request.method not in SAFE_METHODS:
        # No principal: refused before authentication (a 401, a login
        # redirect, an unmatched URL). Any LAN peer can repeat that, and a
        # row each would grow events (kept 400 days) without bound.
        if actor is None:
            return
        action = request.endpoint or "unmatched"
    if not action:
        return
    # Throttled attempts are not written repeatedly by an unauthenticated peer.
    if getattr(g, "audit_throttled", False):
        return
    service = current_app.config.get("SERVICE")
    if service is None or not hasattr(service, "db"):
        return
    actor = actor or "anonymous"
    detail = json.dumps({"actor": actor,
                         "action": action,
                         "outcome": getattr(g, "audit_outcome", str(response.status_code))},
                        ensure_ascii=True, separators=(",", ":"))
    try:
        service.db.fleet.record_event("__access__", datetime.now(timezone.utc).isoformat(),
                                      "access_audit", detail=detail)
    except Exception:
        # A completed operation must not become a false 500 that invites a
        # second attempt. Retain the small, credential-free record in the log.
        current_app.logger.error("Access audit database unavailable: %s", detail)


def bearer_allowed(view):
    """Admit the bearer token to this view's unsafe methods.

    Writes are admitted by endpoint, never by URL prefix: a prefix would
    also admit the live board's end and extend routes. Every marked view
    has its own validator; there is no generic proxy.
    """
    view.bearer_allowed = True
    return view


def _deploy_signed(endpoint):
    """An upgrade route (#551): it checks its own deploy signature, and
    neither a session nor the API bearer token may stand in for it."""
    view = current_app.view_functions.get(endpoint) if endpoint else None
    return getattr(view, "deploy_signed", False) is True


def _bearer_admitted(endpoint):
    view = current_app.view_functions.get(endpoint) if endpoint else None
    return getattr(view, "bearer_allowed", False) is True


auth_blueprint = Blueprint("auth", __name__)


def _safe_next(value):
    """A local absolute path, never an off-site redirect."""
    if (not isinstance(value, str) or not value.startswith("/")
            or "\\" in value):
        return "/"
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or value.startswith("//"):
        return "/"
    return value


def _login_redirect():
    target = (request.full_path[:-1]
              if request.full_path.endswith("?") else request.full_path)
    return redirect(url_for("auth.login", next=target))


def _api_request():
    return request.path == "/api" or request.path.startswith("/api/")


def _web_config():
    service = current_app.config.get("SERVICE")
    config = getattr(service, "config", None)
    return getattr(config, "web", None)


def _has_valid_bearer():
    """Whether Authorization carries the configured stateless API credential."""
    value = request.headers.get("Authorization", "")
    scheme, separator, supplied = value.partition(" ")
    if not separator or scheme.lower() != "bearer" or not supplied:
        return False
    web = _web_config()
    if web is None:
        return False
    found = None
    if web.api_token and _equal(supplied, web.api_token):
        found = ("legacy-operator", frozenset({"operator"}))
    for credential in web.api_tokens:
        if _equal(supplied, credential.token) and credential.enabled:
            found = (credential.name, frozenset(credential.scopes))
    if found is None:
        return False
    g.api_scopes = found[1]
    g.audit_actor = "api:" + found[0]
    return True


def api_permits(endpoint):
    """Current scoped bearer permission, for shared response-field isolation."""
    return scopes_permit(getattr(g, "api_scopes", frozenset()), endpoint,
                         ENDPOINT_PERMISSIONS)


def _require_session_csrf():
    """Apply the existing CSRF contract to an authenticated session."""
    if request.method in SAFE_METHODS:
        return None
    expected = session.get("csrf_token", "")
    supplied = request.headers.get("X-CSRF-Token", "")
    # Only the logout form sends a body field; never parse API bodies
    # (multipart uploads especially) before the header check.
    if not supplied and request.endpoint == "auth.logout":
        supplied = request.form.get("csrf_token", "")
    if not expected or not supplied or not _equal(supplied, expected):
        abort(403, description="Bad or missing CSRF token.")
    return None


def _landing(role, target):
    """Where `role` goes after login: an admin to `target` (already
    local, via _safe_next); any other role to `target` only when it is
    under the role's home path, else home."""
    if role.everything:
        return target
    home = url_for(role.home)
    path = urlsplit(target).path
    return target if path == home or path.startswith(home + "/") else home


def _require_role():
    """Hold a signed-in session to its role's endpoints.

    A refused page redirects home; a refused API call is a bare 403; an
    unknown role ends the session.
    """
    role = _current_session()
    if role is None:
        session.clear()
        if _api_request():
            return jsonify({"description": "Login required."}), 401
        return _login_redirect()
    if role.permits(request.endpoint):
        return None
    if _api_request():
        g.audit_action, g.audit_outcome = request.endpoint or "unmatched", "denied"
        return jsonify({
            "description": "This account is not permitted to use this route."
        }), 403
    return redirect(url_for(role.home))


@auth_blueprint.before_app_request
def require_login_and_csrf():
    """Default-deny, with separate browser-session and bearer paths."""
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if _deploy_signed(request.endpoint):
        return None

    # HTML is session-only; a bearer token never creates a session.
    if not _api_request():
        if session.get("authenticated") is not True:
            return _login_redirect()
        return _require_role() or _require_session_csrf()

    # A session wins over any stray Authorization header; CSRF applies.
    if session.get("authenticated") is True:
        return _require_role() or _require_session_csrf()

    authorization = request.headers.get("Authorization", "")
    if not authorization or not _has_valid_bearer():
        return jsonify({"description": "Login required."}), 401

    if not api_permits(request.endpoint):
        g.audit_action, g.audit_outcome = request.endpoint or "unmatched", "denied"
        return jsonify({"description": "This API credential is not permitted to use this route."}), 403

    # Bearer: every API read, and the writes marked @bearer_allowed.
    # Live-call controls and ack/monitor/reload stay session-only.
    if request.method in SAFE_METHODS or _bearer_admitted(request.endpoint):
        return None
    return jsonify({
        "description": "This route requires an operator session."
    }), 403


@auth_blueprint.app_context_processor
def auth_context():
    # `build` is fixed for the process's life, so it is rendered, not polled.
    # The tabs come from sentinel/web/nav.py, by the same Role as the gate.
    return {"csrf_token": session.get("csrf_token", ""),
            "username": session.get("username", ""),
            "permitted": lambda endpoint: bool(session_role(session)
                                                and session_role(session).permits(endpoint)),
            "build": build_info()}


@auth_blueprint.after_app_request
def prevent_authenticated_response_caching(response):
    # No caching, so Back after logout cannot replay a protected page.
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    _audit(response)
    return response


@auth_blueprint.route("/login", methods=["GET", "POST"])
def login():
    requested_next = request.args.get("next", "/")
    body = request.get_json(silent=True) if request.is_json else None
    if isinstance(body, dict):
        requested_next = body.get("next", requested_next)
    elif request.method == "POST":
        requested_next = request.form.get("next", requested_next)
    target = _safe_next(requested_next)

    current = _current_session()
    if current is not None:
        return redirect(_landing(current, target))

    if request.method == "GET":
        return render_template("login.html", error=None, next_url=target)

    throttle = current_app.extensions["login_throttle"]
    if not throttle.admit(request.remote_addr or "unknown"):
        g.audit_throttled = True
        response = jsonify({"description": "Too many login attempts. Try again in five minutes."})
        response.status_code = 429
        response.headers["Retry-After"] = "300"
        return response

    username = (body.get("username") if isinstance(body, dict)
                else request.form.get("username"))
    password = (body.get("password") if isinstance(body, dict)
                else request.form.get("password"))
    username = username if isinstance(username, str) else ""
    password = password if isinstance(password, str) else ""
    web = _web_config()
    users = web.users if web is not None else ()
    matched = None
    # Scan every user so username lookup time is uniform.
    for user in users:
        if hmac.compare_digest(username.encode("utf-8", "surrogatepass"),
                               user.username.encode("utf-8", "surrogatepass")):
            matched = user
    # Run one hash check even for unknown usernames to avoid timing leaks.
    target_hash = (matched.password_hash
                   if matched is not None and matched.password_hash
                   else _DUMMY_HASH)
    try:
        valid_password = check_password_hash(target_hash, password)
    except (ValueError, TypeError, UnicodeError):
        valid_password = False
    role = (ROLES.get(matched.role) if matched is not None and matched.enabled
            and valid_password else None)
    g.audit_actor = matched.username if matched is not None else "anonymous"
    g.audit_action = "login"
    if role is None:
        g.audit_outcome = "denied"
        if request.is_json:
            return jsonify({"description": "Invalid username or password."}), 401
        return render_template(
            "login.html", error="Invalid username or password.",
            next_url=target), 401

    session.clear()
    session.update(session_values(matched))
    role = session_role(session)
    g.audit_outcome = "succeeded"
    target = _landing(role, target)
    if request.is_json:
        return jsonify({"ok": True, "csrf_token": session["csrf_token"],
                        "role": role.name, "next": target})
    return redirect(target)


@auth_blueprint.get("/account")
def account():
    """A signed-in account without assigned module permissions lands here."""
    return render_template("account.html")


@auth_blueprint.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
