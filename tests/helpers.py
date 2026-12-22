"""Shared test fakes (#179).

Seven test files each carried their own FakePexip and four their own
FakeAlerter, drifting apart as behaviours were added — a new Pexip
behaviour needed updating in up to seven places. The fakes live here now:

* ``FakeCodec`` / ``FakePexip`` — the call plane, as the orchestrator
  drives it: dialling, verification, per-participant and conference
  disconnects, the dial-out fallback.
* ``FakePexipConfig`` — the configuration plane, as Materializer.sync_vmrs
  and the VMR endpoints drive it: list/create/update/delete conferences.
  ``retain_created=True`` makes a created room visible to later
  reconciliation passes in the same test (the web-API tests need that;
  the scheduler tests deliberately do not).
* ``FakeAlerter`` and ``fast_clock`` — the notification sink and the
  no-sleep clock pair the orchestrator tests run on.
* ``edit_mid_materialize`` — a schedule edit landing in a materialize
  pass (#407).
* ``FakePexipOps`` — the operations plane the fleet jobs read: worker
  nodes, registrations, live participants, hangups.
* ``ScriptedProbePexip`` — the dial-out probe's Pexip, which scripts a
  *sequence* of participant states rather than a steady state.
* ``CallListCodec`` / ``NodePexip`` — a codec whose whole call list is
  scripted and a node listing every live participant, for stacked calls.

Configs, services and logged-in clients are built in ``fixtures.py``.
"""

import threading
import types

from werkzeug.security import generate_password_hash

from sentinel.auth import ROLE_ADMIN, ROLE_TUTORING, TUTORING_PERMISSIONS
from sentinel.codec import CodecCommandError
from sentinel.config import WebConfig, WebUserConfig
from sentinel.pexip import PexipError, find_participant_by_identity
from sentinel import zoom_status as _zoom_status
from sentinel.closings import watcher as _closings_watcher


def _refuse_network(method, url, **_kwargs):
    raise AssertionError(f"a test reached the network: {method} {url}")


# The closings watcher fetches public websites; no test may.
_closings_watcher.TRANSPORT_OVERRIDE = _refuse_network
# Nor may the Zoom status watcher.
_zoom_status.TRANSPORT_OVERRIDE = _refuse_network

TEST_CSRF_TOKEN = "test-csrf-token"
TEST_ADMIN_USER = "test-admin"
TEST_ADMIN_PASSWORD = "test-admin-password"
TEST_TUTORING_USER = "test-tutoring"
TEST_TUTORING_PASSWORD = "test-tutoring-password"
TEST_API_TOKEN = "test-api-token-0123456789abcdef0123456789abcdef"
TEST_SECRET_KEY = "test-secret-key-" + "0123456789abcdef" * 2

_TEST_ADMIN_HASH = generate_password_hash(
    TEST_ADMIN_PASSWORD, method="pbkdf2:sha256:1000")
_TEST_TUTORING_HASH = generate_password_hash(
    TEST_TUTORING_PASSWORD, method="pbkdf2:sha256:1000")


def make_test_web_config(
    secret_key=TEST_SECRET_KEY,
    api_token=TEST_API_TOKEN,
    users=None,
):
    """Build a test WebConfig with one admin and one tutoring user."""
    if users is None:
        users = [
            WebUserConfig(TEST_ADMIN_USER, _TEST_ADMIN_HASH, ROLE_ADMIN),
            WebUserConfig(TEST_TUTORING_USER, _TEST_TUTORING_HASH,
                          ROLE_TUTORING, permissions=tuple(TUTORING_PERMISSIONS)),
        ]
    return WebConfig(secret_key=secret_key, api_token=api_token,
                     users=list(users))


def authenticate_client(client, csrf_token=TEST_CSRF_TOKEN,
                        username=TEST_ADMIN_USER, password=TEST_ADMIN_PASSWORD):
    """Log a Flask test client in and give it a stable CSRF value.

    Production generates the value unpredictably. A stable test value keeps
    endpoint fixtures readable while still exercising both session and CSRF
    enforcement on every request. The admin account unless told otherwise.
    """
    response = client.post(
        "/login", data={"username": username, "password": password})
    if response.status_code != 302:
        raise AssertionError(f"test login failed with HTTP {response.status_code}")
    with client.session_transaction() as state:
        state["csrf_token"] = csrf_token
    return client


def authenticated_client(app, csrf_token=TEST_CSRF_TOKEN, **account):
    return authenticate_client(app.test_client(), csrf_token=csrf_token,
                               **account)

CONNECTED_XML = """<Status>
  <Call><Call item="1">
    <RemoteNumber>{dest}</RemoteNumber>
    <Duration>5</Duration><Direction>Outgoing</Direction>
    <Status>Connected</Status><Protocol>Sip</Protocol>
  </Call></Call>
  <SIP><Registration item="1"><Status>Registered</Status></Registration></SIP>
</Status>"""

IDLE_XML = """<Status>
  <SIP><Registration item="1"><Status>Registered</Status></Registration></SIP>
</Status>"""


class FakeCodec:
    """Scriptable per-device behavior:
    dial_ok: dial succeeds; connects: status shows the call Connected."""

    def __init__(self):
        self.behavior = {}          # name -> dict(dial_ok, connects)
        self.dialed = []
        self.disconnected = []

    def set(self, name, dial_ok=True, connects=True):
        self.behavior[name] = {"dial_ok": dial_ok, "connects": connects}

    def dial(self, device, number, protocol="Sip"):
        self.dialed.append((device.name, number))
        b = self.behavior[device.name]
        if not b["dial_ok"]:
            raise CodecCommandError("Dial: rejected by test")
        return {"call_id": "42", "conference_id": "7"}

    def disconnect_call(self, device, call_id=None):
        self.disconnected.append((device.name, call_id))
        return True

    def fetch_status_xml(self, device):
        b = self.behavior[device.name]
        dest = self._last_dest_for(device.name)
        xml = (CONNECTED_XML.format(dest=dest).replace('<Call item="1">', '<Call item="42">')
               if b["connects"] else IDLE_XML)
        return xml.encode(), "https", 10

    def _last_dest_for(self, name):
        for dev_name, number in reversed(self.dialed):
            if dev_name == name:
                return number
        return ""


class FakePexip:
    def __init__(self, sees_participants=True, dialout_rescues=None):
        self.sees = sees_participants
        self.conference_disconnects = []
        self.participant_disconnects = []
        self.dialouts = []
        self.dialout_roles = []
        # When set, dial_out flips this codec's device to "connects", i.e.
        # the room auto-answered Pexip's call.
        self._rescues = dialout_rescues
        # None -> this fake is not being used for external legs.
        self.external_present = None
        # Whether a dialled-out participant answers: connect_time is set the
        # moment the far end picks up and stays null while it only rings,
        # which is the discriminator _verify_dialout_leg (and the probe)
        # reads. False models a room that rings forever.
        self.answers = True

    def find_participant(self, conference, hints):
        if self.external_present is not None:
            # An external leg (#127) is verified by this call alone, so a
            # test can say the site joined (or did not) independently of
            # what the codec legs see.
            hint = next((h for h in hints if h), "")
            return ({"id": "pex-ext-1", "remote_alias": hint,
                     "connect_time": ("2026-07-29T12:00:00" if self.answers
                                      else None)}
                    if self.external_present else None)
        return {"id": "pex-1"} if self.sees else None

    def get_participant(self, participant_id):
        # Exact lookup by the id dial_out returned (#145). Mirrors
        # find_participant's answer so a test's "is the site present?" switch
        # governs both paths — otherwise which lookup the orchestrator picks
        # would silently change what the test asserts.
        if not participant_id:
            return None
        if self.external_present is not None:
            return ({"id": participant_id,
                     "connect_time": ("2026-07-29T12:00:00" if self.answers
                                      else None)}
                    if self.external_present else None)
        if not self.sees:
            return None
        return {"id": participant_id,
                "connect_time": ("2026-07-29T12:00:00" if self.answers
                                 else None)}

    def disconnect_participant(self, participant_id):
        self.participant_disconnects.append(participant_id)
        return True

    def participants(self, conference):
        if not self.external_present:
            return []
        return [{"remote_alias": dest} for _conf, dest in self.dialouts]

    def disconnect_conference(self, name):
        self.conference_disconnects.append(name)
        return True

    def dial_out(self, conference_alias, destination, **kw):
        self.dialouts.append((conference_alias, destination))
        # Kept apart from `dialouts` so the alias assertions elsewhere stay
        # readable; role matters only to the #144 tests.
        self.dialout_roles.append((destination, kw.get("role")))
        if self._rescues is not None:
            codec, device_name = self._rescues
            codec.behavior[device_name]["connects"] = True
        return "pex-dialout-1"


class FakeAlerter:
    def __init__(self):
        self.alerts = []
        # Full detail per raise, for tests asserting severity/scope
        # classification (in-app alerting spec §3).
        self.raised = []
        self.resolved = []

    def notify(self, title, message, severity="warning",
               device_name=None, occurrence_id=None):
        self.alerts.append((title, message))
        self.raised.append({"title": title, "message": message,
                            "severity": severity, "device_name": device_name,
                            "occurrence_id": occurrence_id})

    def resolve_titled(self, device_name, titles, occurrence_id=None,
                       why="cleared"):
        # Every #392 resolve asked for (#439), whether or not a row was open.
        self.resolved.append({"device_name": device_name,
                              "titles": tuple(titles),
                              "occurrence_id": occurrence_id, "why": why})
        return 0

    def titles(self):
        return [t for t, _ in self.alerts]


def fast_clock():
    """A (sleep_fn, monotonic_fn) pair where sleep_fn advances the fake
    clock instead of actually sleeping.

    _verify_leg's retry loop is now bounded by a monotonic deadline (audit
    F7) rather than a fixed poll count, so it has to be paired with a
    monotonic_fn that actually moves — a stubbed sleep_fn next to the real
    time.monotonic default would make a test that never connects spin for
    the real VERIFY_TIMEOUT_SEC instead of returning instantly.
    """
    clock = [0.0]

    def sleep_fn(seconds):
        clock[0] += seconds

    return sleep_fn, lambda: clock[0]


def edit_mid_materialize(db, materializer, edit):
    """Run `edit` from a second thread while `materializer.run()` is part
    way through a pass, as a web or MCP schedule write can land in the
    scheduler's (#407).

    The pass is parked at its first add_occurrence, after it has read the
    schedule. The edit gets the chance to land there, as it used to, and
    then the pass is let go. With the pass holding the DB lock the edit
    waits for it instead, and runs once it finishes.
    """
    parked, resume = threading.Event(), threading.Event()
    errors = []
    real = db.schedule.add_occurrence

    def gated(*args, **kwargs):
        if threading.current_thread() is pass_thread and not parked.is_set():
            parked.set()
            resume.wait(5)
        return real(*args, **kwargs)

    def run(fn):
        def target():
            try:
                fn()
            except Exception as e:          # surfaced below, not swallowed
                errors.append(e)
        return threading.Thread(target=target)

    db.schedule.add_occurrence = gated
    pass_thread = run(materializer.run)
    editor = run(edit)
    try:
        pass_thread.start()
        assert parked.wait(5), "the pass never reached add_occurrence"
        editor.start()
        # Give the edit the chance to land mid-pass, as it did.
        editor.join(0.2)
    finally:
        resume.set()
        pass_thread.join(5)
        if editor.ident is not None:
            editor.join(5)
        del db.schedule.add_occurrence
    assert not pass_thread.is_alive() and not editor.is_alive()
    if errors:
        raise errors[0]


class SignallingLock:
    """Stands in for a session's _recovery_lock and sets `event` when a
    thread has to wait for it. A race test can then tell "the second thread
    is queued behind the first" apart from "it went ahead" without a timed
    wait: either outcome sets the same Event."""

    def __init__(self, lock, event):
        self._lock = lock
        self.event = event

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self.event.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()
        return False


class FakePexipConfig:
    """The configuration plane of PexipClient — what Materializer.sync_vmrs
    and the VMR write endpoints call. Union of the three near-identical
    fakes it replaces (test_scheduler, test_schedule_api, test_csv_import).
    """

    def __init__(self, conferences=None, list_error=None, sip_domain="",
                 default_host_view="", default_guest_view="",
                 create_error=None, delete_error=None, retain_created=False):
        self.conferences = conferences or []
        self.list_error = list_error
        self.create_error = create_error
        self.delete_error = delete_error
        self.retain_created = retain_created
        self.created = []
        self.created_pins = []
        self.created_tags = []
        # (name, host_view, guest_view) per create — kept apart from
        # `created` so alias assertions stay readable.
        self.created_views = []
        self.updates = []
        self.deleted = []
        self.alias_updates = []
        self.cfg = types.SimpleNamespace(
            sip_domain=sip_domain,
            default_host_view=default_host_view,
            default_guest_view=default_guest_view)

    def get_conferences(self):
        if self.list_error:
            raise RuntimeError(self.list_error)
        return self.conferences

    def create_conference(self, name, aliases, pin=None, host_view=None,
                          guest_view=None, tag=None):
        if self.create_error:
            raise RuntimeError(self.create_error)
        self.created.append((name, list(aliases)))
        self.created_views.append((name, host_view, guest_view))
        self.created_pins.append((name, pin))
        self.created_tags.append((name, tag))
        conf = {"id": len(self.created), "name": name, "pin": pin,
                "aliases": [{"alias": a} for a in aliases]}
        if self.retain_created:
            # The web endpoints trigger a reconciliation pass per write, so
            # a second write in the same test must see the room the first
            # one made.
            self.conferences.append(conf)
        return conf

    def add_conference_aliases(self, conference, new_aliases):
        self.alias_updates.append((conference.get("name"), list(new_aliases)))

    def update_conference(self, conference_id, **fields):
        self.updates.append((conference_id, fields))

    def delete_conference(self, conference_id):
        if self.delete_error:
            raise RuntimeError(self.delete_error)
        self.deleted.append(conference_id)


class FakePexipOps:
    """The operations plane: worker nodes, registrations and the live
    participant list, as prepare/apply_listenport and the participant
    hangup read them. One participant, p1, is up; hanging it up removes it.
    """

    def __init__(self):
        self.participants = [{"id": "p1", "conference": "Class",
                              "display_name": "Room", "call_uuid": "c1"}]
        self.disconnected = []

    def get_worker_vms(self):
        return [{"address": "10.0.0.9"}]

    def get_registrations(self):
        return [{"id": 4, "alias": "100@example.org", "node": "10.0.0.9"}]

    def participants_all(self):
        return list(self.participants)

    def disconnect_participant(self, participant_id):
        self.disconnected.append(participant_id)
        self.participants = [p for p in self.participants
                             if p["id"] != participant_id]


class ScriptedProbePexip:
    """Enough of PexipClient to drive the dial-out probe. ``states`` is the
    *sequence* of participant states get_participant returns, one per call,
    which is a different contract from FakePexip's steady state. ``live``
    is the node's participant list; ``dial_error`` makes dial_out raise.
    """

    def __init__(self, states=None, dial_error=None, live=()):
        self.states = list(states or [])
        self.dial_error = dial_error
        self.live = list(live)
        self.dialled = []
        self.disconnected = []
        self.conference_disconnects = []

    def participants_all(self, limit=100):
        return self.live

    def dial_out(self, conference, destination, role="guest",
                 remote_display_name=None):
        if self.dial_error:
            raise self.dial_error
        self.dialled.append((conference, destination, role))
        return "pid-abc"

    def get_participant(self, pid):
        if not self.states:
            return None
        return self.states.pop(0)

    def disconnect_participant(self, pid):
        self.disconnected.append(pid)
        self.states = []          # gone after teardown
        return True

    def disconnect_conference(self, name):
        self.conference_disconnects.append(name)
        return True


CALL_LIST_XML = """<Status><Call>{calls}</Call>
  <SIP><Registration item="1"><Status>Registered</Status></Registration></SIP>
</Status>"""
CALL_XML = """<Call item="{item}"><RemoteNumber>{remote}</RemoteNumber>
  <Duration>60</Duration><Direction>Incoming</Direction>
  <Status>{status}</Status><Protocol>Sip</Protocol></Call>"""


class CallListCodec(FakeCodec):
    """A codec whose whole call list is scripted, as TC7 lists it: one Call
    node per call, the first put OnHold when a second is answered."""

    def __init__(self):
        super().__init__()
        self.calls = {}         # device name -> [(item, remote, status)]
        self.unreachable = set()
        self.fetches = {}

    def dial(self, device, number, protocol="Sip"):
        self.dialed.append((device.name, number))
        self.calls[device.name] = [("1", number, "Connected")]
        return {"call_id": "1", "conference_id": "7"}

    def fetch_status_xml(self, device):
        self.fetches[device.name] = self.fetches.get(device.name, 0) + 1
        if device.name in self.unreachable:
            raise OSError("codec unreachable")
        calls = "".join(CALL_XML.format(item=i, remote=r, status=st)
                        for i, r, st in self.calls.get(device.name, []))
        return CALL_LIST_XML.format(calls=calls).encode(), "https", 10


class NodePexip(FakePexip):
    """Every live participant on the node, in any conference, shaped as the
    status API reports them: a dial-out's far end is destination_alias and
    its source_alias is the VMR's own alias; a dial-in's far end is its
    source_alias. Conference names are the VMR names, not the aliases."""

    def __init__(self, names):
        super().__init__()
        self.names = names      # alias -> conference name
        self.rows = []
        self.fail = set()       # "class" / "all": that listing raises

    def add(self, pid, conference, direction, far_end, source=None,
            connect_time="2026-09-25T08:00:17"):
        row = {"id": pid, "conference": conference,
               "call_direction": direction, "connect_time": connect_time,
               "remote_address": "198.51.100.101", "display_name": far_end}
        if direction == "out":
            row.update(destination_alias=f"sip:{far_end}",
                       source_alias=source or "")
        else:
            row.update(source_alias=f"sip:{far_end}",
                       destination_alias=source or "")
        self.rows.append(row)
        return row

    def remove(self, pid):
        self.rows = [r for r in self.rows if r["id"] != pid]

    def dial_out(self, conference_alias, destination, **kw):
        FakePexip.dial_out(self, conference_alias, destination, **kw)
        pid = f"pex-{len(self.dialouts)}"
        self.add(pid, self.names[conference_alias], "out", destination,
                 source=conference_alias)
        return pid

    def get_participant(self, participant_id):
        return next((dict(r) for r in self.rows if r["id"] == participant_id),
                    None)

    def participants(self, conference):
        if "class" in self.fail:
            raise PexipError("GET participant -> timed out")
        name = self.names.get(conference, conference)
        return [dict(r) for r in self.rows if r["conference"] == name]

    def participants_all(self, limit=100):
        if "all" in self.fail:
            raise PexipError("GET participant -> timed out")
        return [dict(r) for r in self.rows]

    def find_participant(self, conference, hints):
        return find_participant_by_identity(
            self.participants(conference), hints)


def restart_orchestrator(previous):
    """A fresh process's call owner, sharing only its dependencies and DB.

    Call restore_sessions explicitly so tests can also exercise the interval
    before restoration. Codec/Pexip fakes retain the calls still on air.
    """
    from sentinel.orchestrator import Orchestrator

    return Orchestrator(
        previous.config, previous.codec, previous.db, previous.log,
        alerter=previous.alerter, pexip_client=previous.pexip,
        sleep_fn=previous.sleep, monotonic_fn=previous.monotonic,
        fleet_fn=previous.fleet_fn)
