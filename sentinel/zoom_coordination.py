"""Process-local coordination for Zoom account quotas and app credentials.

An account's quotas span apps; its OAuth tokens do not. Production clients
share the default transport and monotonic clock. Injected transports/clocks
form a separate context, so a scratch transport cannot share live credentials.
No API request is retried here and no thread sleeps behind a quota gate.
"""

import hashlib
import math
import threading
import weakref
from collections import OrderedDict


class TokenState:
    def __init__(self):
        self.lock = threading.Lock()
        self.value = None
        self.expires = 0.0
        self.generation = 0


def endpoint_key(method, path):
    """The supported route shape, without meeting IDs, hosts or secrets."""
    parts = path.strip("/").split("/")
    if parts[0] in ("meetings", "users", "past_meetings") and len(parts) > 1:
        parts[1] = "*"
    if parts[0] in ("metrics", "report") and len(parts) > 2:
        parts[2] = "*"
    return method.upper(), "/" + "/".join(parts)


def default_category(path):
    # These are the labels of the endpoints Sentinel uses. A response's
    # X-RateLimit-Category overrides this for the route, if Zoom changes it.
    if path.startswith("/past_meetings/") and path.endswith("/instances"):
        return "medium"
    if path == "/metrics/meetings":
        return "resource-intensive"
    return "heavy" if path.startswith(("/metrics/", "/report/")) else "light"


def write_scope(method, path):
    """A separate meeting-write resource gate when no account quota is proven.

    Create is scoped to its host. Update without a known host is scoped to the
    meeting instead of inventing an account-wide limit. Never store the host
    address or meeting ID in a public exception/status label.
    """
    parts = path.strip("/").split("/")
    if method.upper() == "POST" and len(parts) == 3 and parts[0] == "users" and parts[2] == "meetings":
        resource = "host:" + parts[1].lower()
    elif method.upper() in ("PATCH", "PUT") and len(parts) == 2 and parts[0] == "meetings":
        resource = "meeting:" + parts[1]
    else:
        return None
    return "meeting-write:" + hashlib.sha256(resource.encode()).hexdigest()


class AccountCoordinator:
    def __init__(self, clock):
        self.clock = clock
        self.lock = threading.Lock()
        self._tokens = weakref.WeakValueDictionary()
        self._categories = OrderedDict()
        self._until = OrderedDict()

    def token_state(self, client_id, client_secret):
        key = hashlib.sha256((client_id + "\0" + client_secret).encode()).digest()
        with self.lock:
            state = self._tokens.get(key)
            if state is None:
                state = self._tokens[key] = TokenState()
            return state

    def category(self, method, path):
        with self.lock:
            return self._categories.get(endpoint_key(method, path),
                                        default_category(path))

    def learn_category(self, method, path, category):
        category = str(category or "").lower()
        if category not in ("light", "medium", "heavy", "resource-intensive"):
            return
        with self.lock:
            key = endpoint_key(method, path)
            self._categories[key] = category
            self._categories.move_to_end(key)
            while len(self._categories) > 128:
                self._categories.popitem(last=False)

    def remaining(self, category):
        with self.lock:
            now = self.clock()
            self._until = OrderedDict((key, value) for key, value in self._until.items()
                                      if value > now)
            keys = [category]
            if category in ("heavy", "resource-intensive"):
                keys.append("heavy-daily")
            return max((math.ceil(self._until.get(k, now) - now)
                        for k in keys), default=0)

    def defer(self, category, seconds, *, daily=False):
        # Zoom's Heavy and Resource-intensive APIs share their daily pool.
        key = ("heavy-daily" if daily and category in
               ("heavy", "resource-intensive") else category)
        with self.lock:
            self._until[key] = max(self._until.get(key, 0),
                                   self.clock() + seconds)
            self._until.move_to_end(key)
            while len(self._until) > 256:
                self._until.popitem(last=False)
        return key


_registry = weakref.WeakValueDictionary()
_registry_lock = threading.Lock()


def account_coordinator(account_id, transport, clock):
    # Object identities work for unhashable injected callables as well. Each
    # client retains its callable, so identities cannot be reused while its
    # coordinator is live. The weak registry does not retain retired secrets.
    key = (account_id, id(transport), id(clock))
    with _registry_lock:
        coordinator = _registry.get(key)
        if coordinator is None:
            coordinator = _registry[key] = AccountCoordinator(clock)
        return coordinator
