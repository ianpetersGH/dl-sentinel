#!/usr/bin/env python3
"""A sandboxed DL Sentinel for looking at the UI — never the real service.

    python tools/sandbox_server.py [--port 8088] [--role admin|tutoring]
                                   [--no-zoom] [--no-demo]

Safe by construction: its own config (one dummy device on an unroutable
address, scheduling off) and a fresh database in a temp directory, the real
`sentinel_config.json` never read, `service.start()` never called (so
nothing polls, dials, syncs VMRs or calls Zoom), and 127.0.0.1 only.

`--demo` (the default) imports two tutoring weeks, last week observed with
every variance. Prints throwaway login credentials and bearer token unless
`--auto-login` is passed.
"""

import argparse
import json
import secrets
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

DUMMY_IP = "192.0.2.10"

# The tutoring sheet shape; {monday} is filled in per week.
DEMO_CSV = """{monday},TO,pending,Monday,Tuesday,Wednesday,Thursday,Friday,Saturday,Total
Course Title:,Math,,6:00-7:15,,8:45-10:00,8:45-10:00,,9:00-10:00,1
Virtual Tutor:,Tutor One,,,,,,,,
Virtual Tutor Email:,tutor.one@example.org,,,,,,,,
Zoom Link:,https://zoom.us/j/1000000001,,,,,,,,
District:,Hillcrest,,,,,,,,
Course Title:,Science,,,8:45-10:00,10:15-11:30,10:15-11:30,,,1
Virtual Tutor:,Tutor One,,,,,,,,
Virtual Tutor Email:,tutor.one@example.org,,,,,,,,
Zoom Link:,https://zoom.us/j/1000000001,,,,,,,,
District:,Riverbend,,,,,,,,
Course Title:,Social Studies,,4:00-5:05,3:05-3:30 4:00-4:40,4:00-5:05,3:00-3:30,,,1
Virtual Tutor:,Tutor Two,,,,,,,,
Virtual Tutor Email:,tutor.two@example.org,,,,,,,,
Zoom Link:,https://zoom.us/j/1000000002,,,,,,,,
District:,Hillcrest,,,,,,,,
Course Title:,English,,2:05-3:00,2:05-3:05,2:05-3:00,2:05-3:00,,,1
Virtual Tutor:,Tutor Two,,,,,,,,
Virtual Tutor Email:,tutor.two@example.org,,,,,,,,
Zoom Link:,https://zoom.us/j/1000000002,,,,,,,,
District:,Willowview Valley,,,,,,,,
Course Title:,Spanish,,,1:00-1:45,1:00-1:45,,,,1
Virtual Tutor:,Tutor Three,,,,,,,,
Virtual Tutor Email:,tutor.three@example.org,,,,,,,,
Zoom Link:,https://zoom.us/j/1000000003,,,,,,,,
District:,Riverbend,,,,,,,,
"""

# (day offset from Monday, course, scheduled start) -> what Zoom "saw".
# a_s / a_e are local HH:MM; together is minutes with 2+ people at once.
DEMO_OBSERVATIONS = [
    (0, "English", "14:05", dict(state="completed", a_s="14:03", a_e="15:02",
                                 peak=2, together=52)),
    (0, "Social Studies", "16:00", dict(state="late_start", a_s="16:12",
                                        a_e="17:05", peak=3, together=48)),
    (0, "Math", "18:00", dict(state="not_started",
                              detail="No Zoom meeting overlapped the session")),
    (1, "Science", "08:45", dict(state="completed", a_s="08:44", a_e="09:31",
                                 peak=2, together=44)),
    (1, "Spanish", "13:00", dict(state="completed", a_s="12:58", a_e="13:46",
                                 peak=2, together=30)),
    # A shared link opened early: on time, but the tutor was alone.
    (1, "English", "14:05", dict(state="completed", a_s="13:50", a_e="15:30",
                                 peak=1, together=0)),
    (1, "Social Studies", "15:05", dict(state="completed", a_s="13:50",
                                        a_e="15:30", peak=2, together=24)),
    (1, "Social Studies", "16:00", dict(state="late_start", a_s="16:09",
                                        a_e="16:31", peak=2, together=14)),
    (2, "Math", "08:45", dict(state="completed", a_s="08:45", a_e="10:00",
                              peak=2, together=70)),
    (2, "Science", "10:15", dict(state="late_start", a_s="10:24", a_e="11:10",
                                 peak=2, together=30)),
    (2, "Spanish", "13:00", dict(state="completed", a_s="13:00", a_e="13:45",
                                 peak=2, together=41)),
    (2, "English", "14:05", dict(state="completed", a_s="14:05", a_e="15:00",
                                 peak=2, together=55)),
    (2, "Social Studies", "16:00", dict(state="completed", a_s="16:01",
                                        a_e="17:05", peak=2, together=60)),
    (3, "Math", "08:45", dict(state="completed", a_s="08:46", a_e="10:00",
                              peak=2, together=72)),
    (3, "Science", "10:15", dict(state="completed", a_s="10:15", a_e="11:30",
                                 peak=2, together=74)),
    (3, "English", "14:05", dict(state="completed", a_s="14:04", a_e="15:00",
                                 peak=2, together=55)),
    (3, "Social Studies", "15:00", dict(state="completed", a_s="14:04",
                                        a_e="15:30", peak=2, together=29)),
    (5, "Math", "09:00", dict(state="not_started",
                              detail="No Zoom meeting overlapped the session")),
]


def sandbox_credentials(role="admin"):
    """Throwaway login and bearer token for one sandbox run."""
    return {
        "username": "sandbox",
        "password": secrets.token_urlsafe(12),
        "role": role,
        "api_token": secrets.token_urlsafe(32),
        "secret_key": secrets.token_hex(32),
    }


def sandbox_config(workdir, zoom=True, web=None):
    """The example config made harmless; written to `workdir`."""
    cfg = json.loads((REPO / "sentinel_config.example.json").read_text())
    # One device, because the loader refuses zero.
    cfg["devices"] = [dict(cfg["devices"][0], name="Sandbox Room",
                           ip=DUMMY_IP, monitor=False)]
    cfg["scheduling_enabled"] = False
    # The closings watcher fetches public websites; a sandbox never does.
    cfg["closings"] = {"mode": "off"}
    # Credentials go in the top-level zoom block; tutoring.zoom is the
    # deprecated location and would draw a warning.
    if isinstance(cfg.get("tutoring"), dict):
        cfg["tutoring"].pop("zoom", None)
    cfg["zoom"] = ({"account_id": "sandbox", "client_id": "sandbox",
                    "client_secret": "sandbox"} if zoom else {})
    creds = web or sandbox_credentials()
    cfg["web"] = {
        "secret_key": creds["secret_key"],
        "api_token": creds["api_token"],
        "users": [{
            "username": creds["username"],
            "password_hash": generate_password_hash(creds["password"]),
            "role": creds["role"],
            # Explicit synthetic demo permissions, never a production grant.
            "permissions": ["tutoring.view", "tutoring.create", "tutoring.edit", "tutoring.delete"],
        }],
    }
    path = Path(workdir) / "sentinel_config.json"
    path.write_text(json.dumps(cfg, indent=2))
    return path


def build_service(workdir, zoom=True, web=None):
    """A SentinelService on the sandbox config and a fresh DB. Not started."""
    from sentinel.db import DB
    from sentinel.service import SentinelService
    return SentinelService(config_path=sandbox_config(workdir, zoom, web=web),
                           db=DB(str(Path(workdir) / "sandbox.db")))


def seed_demo(service, today=None, zoom=True):
    """Import last week and this week; observe last week. Returns last
    week's Monday."""
    from sentinel.timeutil import get_zone, parse_local, store_utc
    from sentinel.tutoring.schedule_csv import parse_schedule

    today = today or date.today()
    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(days=7)
    csv_text = "".join(
        DEMO_CSV.format(monday=f"{m.month}/{m.day}/{m.year}")
        for m in (last_monday, this_monday))
    result = parse_schedule(csv_text)
    if not result.valid:
        raise RuntimeError(f"demo CSV did not parse: {result.errors}")
    tz_name = service.config.timezone
    service.tutoring_store.replace_weeks(result.sessions, tz_name)

    tz = get_zone(tz_name)
    store = service.tutoring_store
    rows = store.sessions_for_week(last_monday.isoformat())
    for offset, course, start, seen in DEMO_OBSERVATIONS:
        day = (last_monday + timedelta(days=offset)).isoformat()
        row = next(r for r in rows if r["date"] == day
                   and r["course"] == course and r["start_time"] == start)
        at = lambda hhmm, day=day: store_utc(parse_local(day, hhmm, tz)[0])  # noqa: E731
        fields = {"state": seen["state"], "state_detail": seen.get("detail"),
                  "last_polled_at": at(start),
                  "finalized_at": at("23:00"), "report_attempted_at": at("23:00")}
        if "a_s" in seen:
            sh, sm = map(int, start.split(":"))
            ah, am = map(int, seen["a_s"].split(":"))
            fields.update(actual_start_utc=at(seen["a_s"]),
                          actual_end_utc=at(seen["a_e"]),
                          start_delay_sec=((ah - sh) * 60 + am - sm) * 60,
                          peak_participants=seen["peak"],
                          distinct_participants=seen["peak"],
                          participants_now=0,
                          together_sec=seen["together"] * 60)
        if not zoom:
            # As production reads until the Zoom S2S app exists.
            fields = {"state": "unknown",
                      "state_detail": "Zoom API not configured"}
        store.update_observation(row["id"], **fields)
    return last_monday


# Codec config demo (#537): extra rooms on TEST-NET addresses, never polled.
CONFIG_DEMO_ROOMS = (
    # (name, ip, what the history shows)
    ("Sandbox Room", DUMMY_IP, "matches"),
    ("Sandbox DL Room 1", "192.0.2.11", "drifted"),
    ("Sandbox DL Room 2", "192.0.2.12", "unread"),
    ("Sandbox Cart", "192.0.2.13", "different_codec"),
    ("Sandbox New Room", "192.0.2.14", "never_read"),
    ("Sandbox Spare Cart", "192.0.2.15", "paused"),
)


def _demo_settings(name, **changes):
    """A small, plausible settings list for one demo room."""
    settings = {
        "Audio DefaultVolume": "85",
        "Audio Input HDMI 2 Mode": "On",
        "Audio Input Microphone 1 Level": "58",
        "Conference AutoAnswer Mode": "On",
        "Conference AutoAnswer Mute": "Off",
        "Conference MaxReceiveCallRate": "6000",
        "Network 1 IPStack": "IPv4",
        "Network 1 DNS Domain Name": "example.org",
        "SIP ListenPort": "Off",
        "SIP URI": f"{name.lower().replace(' ', '.')}@example.org",
        "SystemUnit Name": name.upper(),
        "Video DefaultMainSource": "1",
        "Video Output Connector 1 Resolution": "Auto",
    }
    settings.update({k.replace("_", " "): v for k, v in changes.items()})
    return [f"xConfiguration {path}: {value}"
            for path, value in sorted(settings.items()) if value is not None]


def seed_config_demo(service, workdir, now=None):
    """Baselines and a few reads for the Configs tab, one room per status.
    Check now reads nothing: the sandbox's client refuses every request."""
    from sentinel.codec_config import render_snapshot, slug
    from sentinel.config import DeviceConfig

    now = now or datetime.now()
    template = service.config.devices[0]
    for name, ip, _ in CONFIG_DEMO_ROOMS[1:]:
        device = DeviceConfig(name=name, school="Sandbox", ip=ip,
                              monitor=False, type=template.type)
        service.config.devices.append(device)
        service._latest[name] = service._base_row(device)

    baseline_dir = Path(workdir) / "codec_configs"
    baseline_dir.mkdir(exist_ok=True)
    for name, ip, _ in CONFIG_DEMO_ROOMS:
        (baseline_dir / f"{slug(name)}.txt").write_text(render_snapshot(
            name, ip, "Cisco Codec", "ce9.15.3.22", f"FOC{len(name):04d}DEMO",
            _demo_settings(name)), encoding="utf-8")
    # As the snapshot tool leaves it: baselined a month ago.
    month_ago = (now - timedelta(days=30)).isoformat(timespec="seconds")
    (baseline_dir / "_manifest.json").write_text(json.dumps({"devices": {
        name: {"last_changed": month_ago, "last_verified": month_ago}
        for name, _, status in CONFIG_DEMO_ROOMS
        if status not in ("never_read", "paused")}}),
        encoding="utf-8")
    history = service.codec_history
    history.baseline_dir = baseline_dir
    history.client_factory = _RefusingClient
    # Every sandbox room is unmonitored so nothing polls it; only the spare
    # cart shows as paused on the Configs tab.
    history.is_paused = lambda device: device.name == "Sandbox Spare Cart"

    def lines(name, serial=None, version="ce9.15.3.22", **changes):
        return ["# product: Cisco Codec", f"# version: {version}",
                f"# serial: {serial or f'FOC{len(name):04d}DEMO'}",
                *_demo_settings(name, **changes)]

    def at(days, hour=18):
        return (now - timedelta(days=days)).replace(
            hour=hour, minute=0, second=0, microsecond=0).isoformat()

    history.record_reads({
        "Sandbox Room": (lines("Sandbox Room"), None),
        "Sandbox DL Room 1": (lines("Sandbox DL Room 1"), None),
        "Sandbox DL Room 2": (lines("Sandbox DL Room 2"), None),
        "Sandbox Cart": (lines("Sandbox Cart"), None),
    }, at=at(9))
    history.record_reads({
        "Sandbox Room": (lines("Sandbox Room", Audio_DefaultVolume="70"), None),
        "Sandbox DL Room 1": (lines(
            "Sandbox DL Room 1", Conference_AutoAnswer_Mode="Off",
            Audio_DefaultVolume="60"), None),
        "Sandbox DL Room 2": (None, "URLError: timed out"),
        "Sandbox Cart": (lines("Sandbox Cart", serial="FTT9999SWAP",
                               version="ce11.14.3.0",
                               Video_Output_Connector_1_Resolution=None,
                               Video_Presentation_DefaultSource="2"), None),
    }, at=at(2))
    history.record_reads({
        # Put back by hand: matches the baseline again.
        "Sandbox Room": (lines("Sandbox Room"), None),
        "Sandbox DL Room 1": (lines(
            "Sandbox DL Room 1", Conference_AutoAnswer_Mode="Off",
            Audio_DefaultVolume="60", SIP_ListenPort="On"), None),
        "Sandbox DL Room 2": (None, "HTTPError (HTTP 401): Unauthorized"),
        "Sandbox New Room": (None, "URLError: timed out"),
    }, at=at(0, hour=now.hour))


class _RefusingClient:
    """The sandbox's codec client: every read fails, so Check now records
    "unread" and never reaches the network."""

    def get(self, device, path):
        raise ConnectionRefusedError("sandbox: no codec reads")


def install_fake_zoom(app):
    """Meeting/migration browser controls use memory only, never Zoom I/O."""
    from sentinel.zoom_meetings import MeetingRequestError, ROOM_SAFE_SETTINGS

    class Meetings:
        def __init__(self):
            self.rows = {}
            self.create({"host_email": "teacher@example.invalid", "topic": "Sandbox meeting"})

        def create(self, body):
            meeting_id = str(81234567890 + len(self.rows))
            result = {"meeting_id": meeting_id, "topic": body.get("topic"),
                      "type": 3, "recurring": True,
                      "host_email": body.get("host_email"), "passcode": "1234",
                      "crc": f"{meeting_id}.1234@zoomcrc.com",
                      "join_url": f"https://zoom.invalid/j/{meeting_id}",
                      "settings_applied": {key: value for key, (value, _) in ROOM_SAFE_SETTINGS.items()},
                      "warnings": []}
            self.rows[meeting_id] = result
            return dict(result)

        def get(self, meeting_id):
            if str(meeting_id) not in self.rows:
                raise MeetingRequestError("Sandbox meeting not found; use 81234567890 or create a synthetic meeting.")
            return dict(self.rows[str(meeting_id)])

    meetings = Meetings()
    app.extensions["zoom_meetings"] = meetings
    app.extensions["zoom_migration"].meetings = meetings


def wsgi_with_auto_login(app, role):
    """Sign every session-less browser request in as `role`. The secret key
    is random per process, so these sessions are good nowhere else."""
    serializer = app.session_interface.get_signing_serializer(app)
    cookie = app.config.get("SESSION_COOKIE_NAME", "session")
    from sentinel.auth import session_values
    user = next(u for u in app.config["SERVICE"].config.web.users if u.role == role)
    with app.app_context():
        values = session_values(user)
        values["csrf_token"] = "sandbox-csrf"
        token = serializer.dumps(values)
    inner = app.wsgi_app

    def wrapped(environ, start_response):
        has_session = f"{cookie}=" in environ.get("HTTP_COOKIE", "")
        path = environ.get("PATH_INFO", "/")
        if not has_session and environ.get("REQUEST_METHOD") == "GET" \
                and not path.startswith(("/api/", "/static/")):
            query = environ.get("QUERY_STRING")
            start_response("302 Found", [
                ("Location", path + (f"?{query}" if query else "")),
                ("Set-Cookie", f"{cookie}={token}; Path=/; HttpOnly; "
                               "SameSite=Lax")])
            return [b""]
        return inner(environ, start_response)

    return wrapped


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--role", default="admin",
                        choices=("admin", "tutoring"))
    parser.add_argument("--no-zoom", action="store_true",
                        help="show the tutoring tab with Zoom unconfigured")
    parser.add_argument("--no-demo", action="store_true",
                        help="start with an empty database")
    parser.add_argument("--auto-login", action="store_true",
                        help="sign session-less browser requests in automatically")
    args = parser.parse_args(argv)

    from sentinel.web import create_app

    workdir = tempfile.mkdtemp(prefix="sentinel-sandbox-")
    creds = sandbox_credentials(role=args.role)
    service = build_service(workdir, zoom=not args.no_zoom, web=creds)
    demo_week = None
    if not args.no_demo:
        demo_week = seed_demo(service, zoom=not args.no_zoom)
        seed_config_demo(service, workdir)
    else:
        service.codec_history.client_factory = _RefusingClient
    app = create_app(service)
    if not args.no_zoom:
        install_fake_zoom(app)
    if args.auto_login:
        app.wsgi_app = wsgi_with_auto_login(app, args.role)
    print(f"DL Sentinel SANDBOX on http://127.0.0.1:{args.port} "
          f"(role {args.role}; data in {workdir}; no devices, no scheduler, "
          "no Zoom or Pexip calls)", flush=True)
    print(f"  log in with: username={creds['username']!r}  "
          f"password={creds['password']!r}  "
          f"bearer_token={creds['api_token']!r}", flush=True)
    if demo_week:
        print(f"  configs demo: http://127.0.0.1:{args.port}/configs",
              flush=True)
        print(f"  tutoring demo: http://127.0.0.1:{args.port}/tutoring"
              f"#view=week&date={demo_week.isoformat()}", flush=True)
    # Werkzeug's server: this is never a deployment.
    app.run(host="127.0.0.1", port=args.port, threaded=True,
            use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
