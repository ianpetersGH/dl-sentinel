"""The sandbox's showcase: an invented school day, already in progress.

Ten rooms in four fictional districts on TEST-NET addresses, a bell schedule
laid out around the clock at start-up so two classes are always on air, and
five weeks of finished classes behind them for the Reports tab. No school,
room, person or number here is real.

The schedule goes in as the five schedule files, through the importer and
the materializer. Each class that has rung is written through the call log
as the orchestrator writes one, and the fleet history is rolled up by the
nightly job's own code. Only what the poller and the orchestrator keep in
memory (the fleet rows, the live calls, the activity log) is set directly:
nothing polls or dials in the sandbox.
"""

import json
import random
import uuid
from datetime import date, datetime, timedelta

DOMAIN = "video.example.org"
HISTORY_DAYS = 35         # reaches into last month, for the Reports presets
PERIOD_MIN = 60           # bell to bell
LAST_BELL = 24 * 60 - PERIOD_MIN
CLASS_MIN = 55            # the calendar drops the state word from a shorter block
INTO_PERIOD_MIN = 22      # how far into the period on air the clock sits
POLL_MIN = 10             # history needs ratios, not the real 60-second cadence

# Room, district, last octet of its 192.0.2.x address, codec, days since
# that codec last restarted.
FLEET = (
    ("Applegate Studio", "Applegate", 11, "Room Kit Pro", 41),
    ("Applegate DL Room", "Applegate", 12, "Room Kit Plus", 12),
    ("Hillcrest Studio", "Hillcrest", 21, "Room Kit Pro", 87),
    ("Hillcrest DL Room", "Hillcrest", 22, "Room Kit Plus", 3),
    ("Hillcrest Cart", "Hillcrest", 23, "Room Kit Mini", 9),
    ("Riverbend Studio", "Riverbend", 31, "Room Kit Pro", 19),
    ("Riverbend DL Room", "Riverbend", 32, "Room Kit Plus", 2),
    ("Willowview Studio", "Willowview Valley", 41, "Room Kit Pro", 133),
    ("Willowview DL Room", "Willowview Valley", 42, "Room Kit Plus", 6),
    ("Willowview Cart", "Willowview Valley", 43, "Room Kit Mini", 26),
)
FIRMWARE = "ce9.15.3.22"
SWAPPED_ROOM = "Riverbend DL Room"      # its codec was replaced two days ago
SWAPPED_FIRMWARE = "ce11.14.3.0"
PAUSED_ROOM = "Hillcrest Cart"          # a spare, monitoring paused
DOWN_ROOM = "Willowview DL Room"        # off the network since just before period 0
BLIP_ROOM = "Willowview Cart"           # off for a few minutes this morning
WARN_ROOM = "Hillcrest DL Room"
WARN_REASON = "codec diagnostics: Error - CameraDetected: no camera connected"

# Period (0 is on air now), class, what it dials (a VMR alias, or an outside
# room by name) and its rooms. No room is in two classes in one period.
TIMETABLE = (
    (-3, "Mandarin I", "88101", "Applegate Studio;Riverbend Studio;Willowview Studio"),
    (-3, "AP Statistics", "88102", "Hillcrest Studio;Willowview DL Room"),
    (-2, "French III", "88103", "Applegate DL Room;Hillcrest DL Room;Riverbend DL Room"),
    (-2, "College Psychology", "College Psychology (Zoom)", "Willowview Studio"),
    (-1, "Computer Science", "88104", "Applegate Studio;Hillcrest Studio;Willowview Cart"),
    (-1, "Physics", "88105", "Riverbend Studio;Willowview DL Room"),
    (0, "AP Calculus", "88106", "Applegate Studio;Riverbend Studio"),
    (0, "Spanish II", "88107", "Hillcrest Studio;Willowview DL Room"),
    (1, "World History", "88108", "Riverbend DL Room;Willowview Studio;Willowview DL Room"),
    (1, "College Composition", "College Composition (Zoom)", "Applegate DL Room"),
    (2, "Astronomy", "88109", "Applegate Studio;Hillcrest Studio"),
    (2, "Music Theory", "88110", "Riverbend Studio;Willowview Cart"),
    (3, "Creative Writing", "88111", "Applegate DL Room;Riverbend DL Room;Willowview Studio"),
)
OUTSIDE = {"College Composition (Zoom)": "81234567890.1234@zoomcrc.com",
           "College Psychology (Zoom)": "81234567891.5678@zoomcrc.com"}
PAUSED_CLASS = "Astronomy"              # paused since Monday
CANCELLED_CLASS = "Creative Writing"    # called off on the next school day
# Today is scripted rather than rolled, so the day reads the same every run.
TODAY_FAULTS = {("French III", "Riverbend DL Room"): "packet loss",
                ("College Psychology", "Willowview Studio"): "no answer"}
NO_ANSWER = "dial-out placed but room did not answer"
NO_JOIN = "dialed but never connected"  # a codec-dialled Zoom meeting nobody opened
MEETING_NOT_OPENED = 9                  # which a college forgets one day in this many


def devices():
    """The fleet as sentinel_config.json device entries. Monitored, so the
    dashboard reads as a live fleet; nothing polls them (see sandbox_server)."""
    return [{"name": name, "school": school, "ip": f"192.0.2.{octet}",
             "sip_uri": f"88{octet}@{DOMAIN}", "asset_id": f"DEMO-{octet}",
             "model": codec, "auto_answer": True, "monitor": name != PAUSED_ROOM}
            for name, school, octet, codec, _days in FLEET]


def bell_times(minute):
    """{period: (start, end)} in minutes past midnight: period 0 is the one
    `minute` falls in, with three behind it and three ahead. Near midnight
    the periods that would not fit the day move to its other end, so a
    sandbox started late at night still has seven, mostly behind it."""
    on_air = min(max(minute - INTO_PERIOD_MIN, 0) // 5 * 5, LAST_BELL)
    bells = {}
    for period in range(-3, 4):
        start = on_air + period * PERIOD_MIN
        start += 7 * PERIOD_MIN * ((start < 0) - (start > LAST_BELL))
        bells[period] = (start, start + CLASS_MIN)
    return bells


def _hhmm(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _wall(when):
    """An instant as the poller, alerts and log write it: naive host-local."""
    return when.astimezone().replace(tzinfo=None)


def _polled(now, device):
    """When the poller's latest pass reached this room: seconds ago."""
    return _wall(now) - timedelta(seconds=int(device.ip.rsplit(".", 1)[1]))


def _school_days(first, last, weekdays, closed=()):
    day = first
    while day <= last:
        if day.weekday() in weekdays and day.isoformat() not in closed:
            yield day
        day += timedelta(days=1)


def schedule_files(today, bells, weekdays):
    """The five schedule files for this day's timetable, as the Schedule tab
    exports them: {file name: CSV text}."""
    from sentinel import schedule_files as sf

    term = {"days_of_week": ",".join(map(str, weekdays)),
            "start_date": (today - timedelta(days=HISTORY_DAYS)).isoformat(),
            "end_date": (today + timedelta(days=150)).isoformat()}
    classes, rooms = [], []
    for period, name, dials, participants in TIMETABLE:
        start, end = bells[period]
        classes.append({
            "key": sf.class_key(name, ()), "name": name, "participants": participants,
            "start_time": _hhmm(start), "end_time": _hhmm(end), **term,
            "vmr_alias": "" if dials in OUTSIDE else dials,
            "destination": dials if dials in OUTSIDE else "",
            "paused": "yes" if name == PAUSED_CLASS else "no"})
        if dials not in OUTSIDE:
            rooms.append({"name": name, "alias": dials, "managed_by_sentinel": "yes"})
    # A staff day a week and a half back; a delayed opening this morning that
    # took one district's rooms out of first period, unless that is on air.
    staff_day = next(_school_days(today - timedelta(days=13), today, weekdays))
    no_school = [{"date": staff_day.isoformat(), "reason": "Staff development day"}]
    opening, second = sorted(bells.values())[:2]
    if opening != bells[0]:
        no_school.append({"date": today.isoformat(), "reason": "Two-hour delay",
                          "district": "Riverbend", "until": _hhmm(second[0])})
    next_day = next(_school_days(today + timedelta(days=1), today + timedelta(days=7), weekdays))
    cancelled = [{"class_key": c["key"], "date": next_day.isoformat(), "reason": "Field trip"}
                 for c in classes if c["name"] == CANCELLED_CLASS]
    outside = [{"name": name, "destination": dial} for name, dial in OUTSIDE.items()]
    rows = {sf.CLASSES_FILE: classes, sf.ROOMS_FILE: rooms, sf.OUTSIDE_FILE: outside,
            sf.NO_SCHOOL_FILE: no_school, sf.CANCELLATIONS_FILE: cancelled}
    return {name: sf.write_csv(sf.COLUMNS[name], rows[name]) for name in sf.CSV_FILES}


def _import_schedule(service, first, today, bells, weekdays):
    """Apply the files, add the school days already gone (the materializer
    only looks forward), then materialize today onward."""
    from sentinel import schedule_apply
    from sentinel.materialize import Materializer

    db, config = service.db, service.config
    files = schedule_files(today, bells, weekdays)
    plan = schedule_apply.plan_apply(db, config, files, today.isoformat())
    schedule_apply.apply_plan(db, plan, today.isoformat())
    # As the materializer leaves a room Pexip has confirmed.
    for number, vmr in enumerate(db.schedule.list_vmrs(), start=1):
        db.schedule.set_vmr_provision_state(vmr["id"], "created", conference_id=100 + number)
    service._known_vmr_aliases = {vmr["alias"] for vmr in db.schedule.list_vmrs()}

    paused_from = today - timedelta(days=today.weekday())
    closed, series = db.schedule.get_exception_days(), db.schedule.list_series()
    for day in _school_days(first, today - timedelta(days=1), weekdays, closed):
        for row in series:
            db.schedule.add_occurrence(
                row["id"], day.isoformat(),
                status="paused" if row["paused"] and day >= paused_from else "pending")
    Materializer(db, timezone_name=config.timezone, devices=config.devices).run()


def _outages(first, today, bells, now, tz, weekdays):
    """{room: [(from, until or None)]}: when each room was off the network.
    Past days are rolled; today has the two the dashboard shows."""
    from sentinel.timeutil import parse_local

    def at(day, minute):
        return parse_local(day.isoformat(), _hhmm(minute), tz)[0]

    day_start, day_end = min(bells.values())[0], max(bells.values())[1]
    out = {name: [] for name, *_ in FLEET}
    for day in _school_days(first, today - timedelta(days=1), weekdays):
        for name in out:
            rng = random.Random(f"{day} {name} outage")
            chance = 0.10 if name == DOWN_ROOM else 0.04 if "Cart" in name else 0.012
            if name != PAUSED_ROOM and rng.random() < chance:
                start = at(day, rng.randrange(day_start, day_end))
                out[name].append((start, start + timedelta(minutes=rng.randint(8, 70))))
    # Three hours ago is between that room's classes, wherever the day sits.
    blip = now - timedelta(minutes=188)
    if blip.astimezone(tz).date() == today:
        out[BLIP_ROOM].append((blip, blip + timedelta(minutes=12)))
    out[DOWN_ROOM].append((min(at(today, max(bells[0][0] - 3, 0)), now), None))
    return out


def _is_down(spans, when):
    return any(start <= when and (end is None or when < end) for start, end in spans)


def _fate(rng, down, script):
    """What went wrong with one room's call, if anything."""
    if down:
        return "no answer"
    if script is not None:
        return script or None
    roll = rng.random()
    return ("no answer" if roll < 0.006 else "packet loss" if roll < 0.025
            else "second try" if roll < 0.06 else "dropped" if roll < 0.075 else None)


def _run_class(service, occ, start, end, now, outages, scripted):
    """Write one class that has rung through the call log, as the
    orchestrator does at the bell and the scheduler at its end. A class whose
    end has not come is left open, for the orchestrator to restore."""
    from sentinel.call_origin import capture_origin
    from sentinel.closures import open_participants
    from sentinel.constants import (
        DIAL_ATTEMPTS, DIAL_DIRECTION_CODEC, DIAL_DIRECTION_PEXIP, LEG_CONNECTED,
        LEG_DISCONNECTED, LEG_FAILED, LEG_PENDING, NOTE_PEXIP_DIALOUT, NOTE_RECOVERED,
        SESSION_ACTIVE, SESSION_DISCONNECTED, SESSION_FAILED, SESSION_PARTIAL)
    from sentinel.destinations import KIND_EXTERNAL, resolve_series_destination

    db, config = service.db, service.config
    by_name = {device.name: device for device in config.devices}
    rooms = open_participants(occ)
    destination, kind, _ = resolve_series_destination(
        occ, db.schedule.list_external_destinations())
    external = kind == KIND_EXTERNAL
    direction = DIAL_DIRECTION_CODEC if external else DIAL_DIRECTION_PEXIP
    live = end > now
    rng = random.Random(f"{occ['date']} {occ['name']}")
    session_id = db.calls.record_owned_session(
        destination, start.isoformat(),
        [dict(device_name=room, state=LEG_PENDING, school=by_name[room].school,
              dial_direction=direction) for room in rooms],
        occurrence_id=occ["occurrence_id"], destination_kind=kind, dial_direction=direction,
        origin_runtime=json.dumps(
            capture_origin(config, [by_name[room] for room in rooms]), sort_keys=True))

    forgotten = external and not (date.fromisoformat(occ["date"]).toordinal()
                                  + len(occ["name"])) % MEETING_NOT_OPENED
    fates = {}
    for room in rooms:
        fate = fates[room] = _fate(
            rng, _is_down(outages[room], start),
            TODAY_FAULTS.get((occ["name"], room), "") if scripted
            else "no answer" if forgotten else None)
        joined = start + timedelta(seconds=rng.randint(3, 14) + 71 * (fate == "second try"))
        leg = {"state": LEG_FAILED, "attempts": DIAL_ATTEMPTS,
               "last_error": NO_JOIN if external else NO_ANSWER}
        if fate != "no answer":
            loss = rng.uniform(5.5, 9.5) if fate == "packet loss" else rng.uniform(0, 0.9)
            leg = {"state": LEG_CONNECTED if live else LEG_DISCONNECTED,
                   "attempts": 1 + (fate == "second try"),
                   "connected_at": joined.isoformat(),
                   "disconnected_at": None if live else end.isoformat(),
                   "max_packet_loss_pct": round(loss, 1),
                   "quality_flag": "degraded" if fate == "packet loss" else "ok"}
            if external:
                leg["codec_call_id"] = str(rng.randint(2, 60))
            else:
                leg.update(pexip_verified=True, note=NOTE_PEXIP_DIALOUT,
                           pexip_participant_id=str(uuid.UUID(int=rng.getrandbits(128))))
            if fate == "dropped":
                leg.update(drop_count=1, redials=1, note=f"{NOTE_RECOVERED} (re-dial 1)")
        db.calls.update_leg(session_id, room, **leg)

    answered = sum(fate != "no answer" for fate in fates.values())
    clean = answered == len(rooms) and "packet loss" not in fates.values()
    status = ("failed" if not answered else "degraded" if not clean
              else "active" if live else "completed")
    if live:
        db.calls.update_session_state(session_id, (
            SESSION_FAILED if not answered else
            SESSION_ACTIVE if answered == len(rooms) else SESSION_PARTIAL))
        db.schedule.update_occurrence_status(occ["occurrence_id"], status)
    else:
        ended = (end + timedelta(seconds=2)).isoformat()
        db.calls.update_session_state(session_id, SESSION_DISCONNECTED, ended_at=ended)
        db.schedule.update_occurrence_status(occ["occurrence_id"], status, ended_at=ended)


def _play_classes(service, first, today, now, tz, outages):
    """Run every class whose bell has rung. One morning two weeks back the
    service was down through first period, which is what "missed" means."""
    from sentinel.constants import SERVICE_EVENT_DEVICE
    from sentinel.timeutil import occurrence_window

    db = service.db
    occurrences = db.schedule.get_occurrences(first.isoformat(), today.isoformat())
    days = sorted({occ["date"] for occ in occurrences if occ["date"] < today.isoformat()})
    outage_day = days[len(days) // 2] if days else None
    first_bell = min((occ["start_time"] for occ in occurrences), default=None)
    for occ in occurrences:
        try:
            start, end = occurrence_window(occ, tz)
        except ValueError:      # lost to a DST change; the scheduler skips it too
            continue
        if occ["status"] != "pending" or start > now:
            continue
        if occ["date"] == outage_day and occ["start_time"] == first_bell:
            db.schedule.update_occurrence_status(occ["occurrence_id"], "missed")
            continue
        _run_class(service, occ, start, end, now, outages,
                   scripted=occ["date"] == today.isoformat())
    if outage_day:
        db.fleet.record_event(SERVICE_EVENT_DEVICE, f"{outage_day}T{first_bell}:00",
                              "service_downtime", detail="gap_sec=4380")


def _fleet_history(service, first, today, now, tz, outages, warn_since):
    """Polls, call and outage events, last-seen and the nightly rollup for
    every monitored room, read back from the call log just written.
    Returns {room: [(joined, left or None, far end)]} in wall-clock time."""
    from sentinel.constants import (
        HEARTBEAT_MAINTENANCE, HEARTBEAT_POLLER, HEARTBEAT_SCHEDULER,
        STATUS_DOWN, STATUS_IN_CALL, STATUS_OK, STATUS_WARN)
    from sentinel.rollup import RollupJob

    db, fleet = service.db, service.db.fleet
    calls = {device.name: [] for device in service.config.devices}
    for leg in db.calls.legs_in_range(first.isoformat(), today.isoformat(), tz):
        if leg["connected_at"]:
            far_end = (leg["destination"] if "@" in leg["destination"]
                       else f"{leg['destination']}@{DOMAIN}")
            left = leg["disconnected_at"]
            calls[leg["device_name"]].append((
                _wall(datetime.fromisoformat(leg["connected_at"])),
                _wall(datetime.fromisoformat(left)) if left else None, far_end))

    midnight = datetime.combine(first, datetime.min.time())
    for index, device in enumerate(d for d in service.config.devices if d.monitor):
        name = device.name
        down = [(_wall(a), _wall(b) if b else None) for a, b in outages[name]]
        for joined, left, far_end in calls[name]:
            if left:
                fleet.record_event(name, joined.isoformat(), "call_start",
                                   detail=f"far_end={far_end}")
                fleet.record_event(name, left.isoformat(), "call_end",
                                   detail=f"far_end={far_end}")
        # Only an outage is written as a transition, so the uptime report's
        # flap count counts outages and not every class a room joined.
        for start, end in down:
            fleet.record_event(name, start.isoformat(), "transition", STATUS_OK, STATUS_DOWN)
            if end:
                fleet.record_event(name, end.isoformat(), "transition", STATUS_DOWN, STATUS_OK)
        if name == WARN_ROOM:
            fleet.record_event(name, _wall(warn_since).isoformat(), "transition",
                               STATUS_OK, STATUS_WARN, WARN_REASON)

        polled, ahead, seen = _polled(now, device), list(calls[name]), None
        ts = first_poll = midnight + timedelta(seconds=7 * index)
        while True:
            while ahead and ahead[0][1] and ahead[0][1] <= ts:
                del ahead[0]
            status = (STATUS_DOWN if _is_down(down, ts) else
                      STATUS_WARN if name == WARN_ROOM and ts >= _wall(warn_since) else
                      STATUS_IN_CALL if ahead and ahead[0][0] <= ts else STATUS_OK)
            up = status != STATUS_DOWN
            fleet.record_poll(name, ts.isoformat(), status,
                              28 + (ts.minute * 7 + index * 11) % 45 if up else None)
            if up:
                seen = ts
            if ts == polled:
                break
            ts = min(ts + timedelta(minutes=POLL_MIN), polled)
        fleet.upsert_seen(name, first_poll.isoformat(), STATUS_OK)
        if seen:
            fleet.upsert_seen(name, seen.isoformat(), STATUS_OK)
        fleet.upsert_seen(name, polled.isoformat(), status)

    # Today included, and a day either side for a host whose date is not
    # the timezone's: a day with no polls rolls up to nothing.
    rollup = RollupJob(db, service.config)
    for back in range(HISTORY_DAYS + 1, -2, -1):
        rollup.run_for_date((today - timedelta(days=back)).isoformat())
    # Opened only now: the rollup counts a call with no end to midnight.
    for name, room_calls in calls.items():
        for joined, left, far_end in room_calls:
            if left is None:
                fleet.record_event(name, joined.isoformat(), "call_start",
                                   detail=f"far_end={far_end}")
    # Dated by hand: a stored time is history, and claims nothing about
    # this process's threads, which are not running.
    stamp = now.isoformat()
    monitored = sum(device.monitor for device in service.config.devices)
    db.record_heartbeat(HEARTBEAT_POLLER, ts=stamp, detail=f"{monitored} device(s) polled")
    db.record_heartbeat(HEARTBEAT_SCHEDULER, ts=stamp, detail="2 occurrence(s) checked")
    db.record_heartbeat(HEARTBEAT_MAINTENANCE, ts=stamp)
    return calls


def _today_story(service, today, now, tz, outages, warn_since):
    """Today's alerts, and the activity log as (wall time, line): what the
    scheduler, orchestrator and poller would have said about the day so far."""
    from sentinel.constants import SEV_CRITICAL, SEV_WARNING, STATUS_DOT
    from sentinel.destinations import describe
    from sentinel.timeutil import occurrence_window, parse_local

    db = service.db
    ips = {device.name: device.ip for device in service.config.devices}
    lines = []

    def say(when, line):
        lines.append((_wall(min(when, now)), line))

    def alert(when, severity, title, message, device=None, occurrence=None,
              cleared=None, how="ack"):
        say(when, f"ALERT: {title} — {message}")
        alert_id = db.alerts.insert_alert(
            _wall(min(when, now)).isoformat(), severity, title, message,
            device_name=device, occurrence_id=occurrence)
        if cleared and cleared <= now:
            db.alerts.resolve_alerts([alert_id], how=how, ts=_wall(cleared).isoformat())

    for occ in db.schedule.get_occurrences(today.isoformat(), today.isoformat()):
        if occ["session_id"] is None:
            continue
        session = db.calls.session_detail(occ["session_id"])
        start, end = occurrence_window(occ, tz)
        tag, number = f"Session {session['id']}", occ["occurrence_id"]
        label = describe(session["destination"], session["destination_kind"])
        # An operator acks a finished class's alerts; a live class's stay open.
        acked = end + timedelta(minutes=4) if occ["ended_at"] else None
        say(start, f"{tag}: connecting {len(session['legs'])} room(s) to {label}")
        say(start + timedelta(seconds=1), f"Scheduler: Started occurrence {number} "
            f"for series {occ['name']} ({tag})")
        lossy = []
        for leg in session["legs"]:
            room = leg["device_name"]
            if leg["connected_at"]:
                say(datetime.fromisoformat(leg["connected_at"]), f"{tag}: {room} connected"
                    + (" via Pexip dial-out" if leg["pexip_verified"] else ""))
                lossy += [room] * (leg["quality_flag"] == "degraded")
                continue
            failed_at = start + timedelta(seconds=76)
            say(failed_at, f"ALERT-WORTHY {tag}: {room} FAILED — {leg['last_error']}")
            alert(failed_at, SEV_CRITICAL, "Call Failed",
                  f"{room} failed to dial {label}: {leg['last_error']}",
                  device=room, occurrence=number, cleared=acked)
        where = occ["vmr_alias"] or next(
            name for name, dial in OUTSIDE.items() if dial == session["destination"])
        if occ["status"] == "failed":
            alert(start + timedelta(seconds=80), SEV_CRITICAL, "Class Failed to Connect",
                  f"{occ['name']} ({occ['date']}): no room connected to {where}.",
                  occurrence=number, cleared=acked)
        elif lossy:
            alert(start + timedelta(minutes=9), SEV_WARNING, "Class Quality Degraded",
                  f"{occ['name']} ({occ['date']}): sustained packet loss on "
                  f"{', '.join(lossy)}. The rooms are connected but the class may be "
                  f"unusable.", occurrence=number, cleared=acked)
        elif occ["status"] == "degraded":
            alert(start + timedelta(seconds=80), SEV_WARNING, "Class Degraded",
                  f"{occ['name']} ({occ['date']}): some rooms did not connect to {where}.",
                  occurrence=number, cleared=acked)
        if occ["ended_at"]:
            say(end + timedelta(seconds=2), f"Scheduler: Disconnected occurrence {number} ({tag})")

    midnight = parse_local(today.isoformat(), "00:00", tz)[0]
    for room, spans in outages.items():
        for start, end in spans:
            if start < midnight:
                continue
            say(start, f"{_wall(start):%H:%M} {room} {STATUS_DOT['DOWN']} DOWN (was OK)")
            alert(start, SEV_CRITICAL, "Device DOWN", f"{room} ({ips[room]}) went down",
                  device=room, cleared=end, how="recovered")
            if end:
                say(end, f"{_wall(end):%H:%M} {room} {STATUS_DOT['OK']} OK (was DOWN)")
    say(warn_since, f"{_wall(warn_since):%H:%M} {WARN_ROOM} {STATUS_DOT['WARN']} WARN (was OK)")
    alert(warn_since, SEV_WARNING, "Codec Diagnostic Error",
          f"{WARN_ROOM} ({ips[WARN_ROOM]}): {WARN_REASON}", device=WARN_ROOM)
    return sorted(lines)


def _fleet_rows(service, now, calls, outages, warn_since):
    """The dashboard's rows: what the poller's last pass would have left."""
    from sentinel.constants import STATUS_DOWN, STATUS_IN_CALL, STATUS_OK, STATUS_WARN

    db, wall_now = service.db, _wall(now)
    rows = {}
    for (name, _school, octet, codec, days), device in zip(
            FLEET, service.config.devices, strict=True):
        row = rows[name] = service._base_row(device, snapshot_sip=device.sip_uri)
        if not device.monitor:
            continue
        polled = _polled(now, device)
        booted = timedelta(days=days, hours=octet % 9, minutes=octet)
        ended = [left for _joined, left, _far in calls[name] if left]
        row.update(status=STATUS_OK, uptime_pct=db.fleet.uptime_pct(name, 24),
                   latency_ms=30 + octet, last_poll=polled.isoformat(),
                   last_change=max(ended).isoformat() if ended else None,
                   alerted=bool(db.alerts.active_alerts_for_device(name)),
                   model=f"Cisco {codec}",
                   sw_version=SWAPPED_FIRMWARE if name == SWAPPED_ROOM else FIRMWARE,
                   uptime_sec=int(booted.total_seconds()), asset_seen_at=polled.isoformat())
        live = [(joined, far) for joined, left, far in calls[name] if left is None]
        if live:
            joined, far_end = live[-1]
            minutes = int((wall_now - joined).total_seconds() // 60)
            row.update(status=STATUS_IN_CALL, last_change=joined.isoformat(),
                       call_info={"far_end": far_end, "duration": f"{minutes}m"})
        if name == WARN_ROOM:
            row.update(status=STATUS_WARN, warn_reason=WARN_REASON,
                       last_change=_wall(warn_since).isoformat())
        if _is_down(outages[name], now):
            since = _wall(outages[name][-1][0])
            row.update(status=STATUS_DOWN, latency_ms=None, error="TimeoutError: timed out",
                       last_change=since.isoformat(), call_info=None,
                       asset_seen_at=db.fleet.last_seen(name))
    return rows


def seed_showcase(service):
    """Seed the day into a service built on `devices()`. Returns today's
    date in the service's timezone."""
    from sentinel.constants import LEG_CONNECTED, NOTE_PEXIP_DIALOUT
    from sentinel.timeutil import get_zone, now_utc

    if [device.name for device in service.config.devices] != [room[0] for room in FLEET]:
        raise ValueError("seed_showcase needs a service built on devices()")
    tz = get_zone(service.config.timezone)
    now = now_utc().replace(microsecond=0)
    local = now.astimezone(tz)
    today = local.date()
    bells = bell_times(local.hour * 60 + local.minute)
    warn_since = max(now - timedelta(minutes=128),
                     local.replace(hour=0, minute=1).astimezone(now.tzinfo))
    first = today - timedelta(days=HISTORY_DAYS)
    weekdays = sorted({0, 1, 2, 3, 4, today.weekday()})   # a weekend run still has a today
    with service.db.transaction():
        _import_schedule(service, first, today, bells, weekdays)
        outages = _outages(first, today, bells, now, tz, weekdays)
        _play_classes(service, first, today, now, tz, outages)
        calls = _fleet_history(service, first, today, now, tz, outages, warn_since)
        story = _today_story(service, today, now, tz, outages, warn_since)
        service.db.fleet.record_event(
            PAUSED_ROOM, (_wall(now) - timedelta(days=6, hours=2)).isoformat(),
            "monitor_paused", detail="source=web")
        rows = _fleet_rows(service, now, calls, outages, warn_since)

    # The grid opens on the day's own hours rather than the example's 07:00-17:00.
    service.config.schedule_day_start = _hhmm(min(bells.values())[0] // 60 * 60)
    service.config.schedule_day_end = _hhmm(min(-(-max(bells.values())[1] // 60) * 60, 1439))
    with service._state_lock:
        service._latest.update(rows)
        service._log.extendleft(
            f"{when:%Y-%m-%d %H:%M:%S}  {line}" for when, line in reversed(story))
    # The classes on air come back as they would after a restart; Pexip
    # confirmed those rooms when they joined, so say so.
    service.orchestrator.restore_sessions()
    for session in service.orchestrator.sessions():
        for leg in session.legs:
            leg.recovery_check_required = False
            if leg.state == LEG_CONNECTED and leg.pexip_participant_id:
                service.orchestrator._set_leg(leg, LEG_CONNECTED, pexip_verified=True,
                                              note=NOTE_PEXIP_DIALOUT)
    return today
