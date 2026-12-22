"""The live class board: a pure projection.

The database's occurrences and call log, the orchestrator's session
snapshot, the poller's fleet snapshot and the config go in; the board dict
`/api/board` serves comes out. Nothing here writes or dials.
"""

from datetime import datetime, timedelta

from .closures import closed_rooms, open_participants
from .constants import EXTENSION_CAP_SEC, LIVE_OCCURRENCE_STATUSES
from .db import parse_json_list
from .destinations import (KIND_EXTERNAL, describe, registry_row,
                           resolve_series_destination)
from .orchestrator import SESSION_CONNECTING
from .readiness import (compute_class_readiness, compute_handoffs,
                        compute_suggested_action,
                        is_direct_external)
from .reports import get_room_scorecard
from .timeutil import get_zone, now_utc, occurrence_window


def class_board(db, config, sessions, fleet, *, known_vmr_aliases=None,
                registered_aliases=None, window_minutes=90,
                pexip_configured=None):
    """Each class near now: its occurrence, the orchestrator's session and
    legs (`sessions`, a sessions_snapshot()), and what the poller sees of
    each room (`fleet`, a fleet_snapshot()). The two alias sets feed
    readiness; None means "do not check". `pexip_configured` is whether a
    Pexip client exists; None reads it off `config`."""
    if pexip_configured is None:
        pexip_configured = config.pexip is not None
    return _Board(db, config, known_vmr_aliases, registered_aliases,
                  pexip_configured).build(sessions, fleet, window_minutes)


class _Board:
    def __init__(self, db, config, known_vmr_aliases, registered_aliases,
                 pexip_configured):
        self.db = db
        self.config = config
        self.pexip_configured = pexip_configured
        self.known_vmr_aliases = known_vmr_aliases
        self.registered_aliases = registered_aliases

    def build(self, sessions, fleet, window_minutes):
        now = now_utc()
        local = now.astimezone(get_zone(self.config.timezone))
        today = local.strftime("%Y-%m-%d")
        yesterday = (local - timedelta(days=1)).strftime("%Y-%m-%d")

        scorecard = get_room_scorecard(self.db, self.config)
        sessions = {s["id"]: s for s in sessions}
        # Hoisted: the same probe map serves every class on the board.
        probes = self.db.fleet.latest_dialout_probes()
        # Likewise one registry read for every class.
        external_rooms = self.db.schedule.list_external_destinations()

        occurrences = [occ for date in (yesterday, today)
                       for occ in self.db.schedule.get_pending_occurrences_for_day(date)]
        classes = []
        for occ in occurrences:
            entry = self._board_entry(occ, sessions, fleet, now, window_minutes,
                                      scorecard=scorecard, probes=probes,
                                      external_rooms=external_rooms,
                                      occurrences=occurrences)
            if entry is not None:
                classes.append(entry)

        classes.sort(key=lambda c: (c["starts_at"] or "", c["name"]))
        return {
            "generated_at": now.isoformat(),
            "timezone": self.config.timezone,
            "classes": classes,
        }

    def _board_entry(self, occ, sessions, fleet, now, window_minutes,
                     scorecard=None, probes=None, external_rooms=None, occurrences=()):
        live = occ.get("status") in LIVE_OCCURRENCE_STATUSES and not occ.get("ended_at")
        if (occ.get("paused") or occ.get("status") == "paused") and not live:
            return None

        tz = get_zone(self.config.timezone)
        try:
            starts, ends = occurrence_window(occ, tz)
        except ValueError:
            return None

        # Anything running now, or starting soon enough to be worth watching.
        if not live and now > ends + timedelta(minutes=window_minutes):
            return None
        if not live and starts > now + timedelta(minutes=window_minutes):
            return None

        if scorecard is None:
            scorecard = get_room_scorecard(self.db, self.config)
        if external_rooms is None:
            external_rooms = self.db.schedule.list_external_destinations()

        session = sessions.get(occ["session_id"])
        legs_by_room = self._board_legs(occ["session_id"], session)

        # Rooms a district closure left out are listed after the others as
        # closed: not dialled, never red, not in readiness.
        participants = open_participants(occ) or []
        closed = closed_rooms(occ)

        # A session freezes what was dialled, even if the series changes.
        # Before the bell use the occurrence; bridged classes hold our VMR.
        recorded = session
        if recorded is None and occ["session_id"] is not None:
            recorded = self.db.calls.session_for_occurrence(occ["occurrence_id"])
        session_kind = (recorded or {}).get("destination_kind")
        room_pair = (recorded or {}).get("transport") == "room_pair"
        is_external = (session_kind == KIND_EXTERNAL if session_kind else
                       is_direct_external(occ.get("destination_kind"),
                                          occ.get("external_mode")))
        legs = []
        for room in participants:
            leg = legs_by_room.get(room, {})
            device = fleet.get(room, {})
            dev_cfg = next((d for d in self.config.devices if d.name == room), None)
            ip = dev_cfg.ip if dev_cfg else device.get("ip")
            port = dev_cfg.port if dev_cfg else device.get("port", 443)
            auto_answer = dev_cfg.auto_answer if dev_cfg else False
            has_sip_uri = bool(dev_cfg and dev_cfg.sip_uri)

            suggested = compute_suggested_action(
                leg_state=leg.get("state"),
                device_status=device.get("status"),
                error=leg.get("error"),
                attempts=leg.get("attempts"),
                auto_answer=auto_answer,
                has_sip_uri=has_sip_uri,
                is_external=is_external,
                pexip_verified=leg.get("pexip_verified"),
                start_in_progress=(session or {}).get("state") == SESSION_CONNECTING,
                redials=leg.get("redials"),
                pexip_configured=self.pexip_configured,
            )

            history = scorecard.get(room, {
                "attempts": 0, "failed": 0, "first_try_pct": None,
                "mid_class_drops": 0, "last_failure": None, "last_ok": None,
                "trend": "stable", "attempts_30d": 0, "failed_30d": 0,
            })

            legs.append({
                "device_name": room,
                "school": device.get("school") or (dev_cfg.school if dev_cfg else None),
                "ip": ip,
                "port": port,
                "leg_state": leg.get("state"),
                "device_status": device.get("status"),
                # Direct calls have no Pexip verification. Preserve positive
                # VMR evidence even after the Pexip client is removed.
                "pexip_verified": (leg.get("pexip_verified")
                                   if not room_pair and not is_external and (self.pexip_configured
                                                           or leg.get("pexip_verified")) else None),
                "connected_at": leg.get("connected_at"),
                "duration_sec": self._leg_duration(leg, now),
                "quality_flag": leg.get("quality_flag"),
                "max_packet_loss_pct": leg.get("max_packet_loss_pct"),
                "attempts": leg.get("attempts"),
                "error": leg.get("error"),
                "note": leg.get("note"),
                "suggested_action": suggested,
                "history": history,
                "external": False,
                "destination_label": None,
                "dial_direction": leg.get("dial_direction"),
                "peer_role": leg.get("peer_role"),
                "peer_destination": leg.get("peer_destination"),
                # A room in the call twice, or in another call too. From the
                # live session only; the call log does not keep it.
                "stacked_calls": leg.get("stacked_calls") or [],
                # Zoom-bound: whether Zoom has the room in the meeting.
                "zoom_far_end": leg.get("zoom_far_end") or [],
            })

        for room in closed:
            dev_cfg = next((d for d in self.config.devices if d.name == room), None)
            legs.append({
                "device_name": room,
                "school": dev_cfg.school if dev_cfg else None,
                "ip": dev_cfg.ip if dev_cfg else None,
                "port": dev_cfg.port if dev_cfg else None,
                "leg_state": "closed",
                "device_status": fleet.get(room, {}).get("status"),
                "pexip_verified": None, "connected_at": None,
                "duration_sec": None, "quality_flag": None,
                "max_packet_loss_pct": None, "attempts": None, "error": None,
                "note": occ.get("closure_note") or "district closed",
                "suggested_action": {"action": None, "label": "Closed",
                                     "why": occ.get("closure_note") or "",
                                     "blocked_reason": "district closed"},
                "history": None,
                "external": False,
                "closed": True,
                "destination_label": None,
                "dial_direction": None,
                "stacked_calls": [],
                "zoom_far_end": [],
            })

        # External participants: no codec, school or uptime to show, and
        # nothing here drops one, so Re-dial is the only button.
        for site in self._board_external_sites(occ, legs_by_room):
            name = site.get("site")
            if not name:
                continue
            leg = legs_by_room.get(name, {})
            legs.append({
                "device_name": name,
                "school": None, "ip": None, "port": None,
                "leg_state": leg.get("state"),
                "device_status": None,
                "pexip_verified": leg.get("pexip_verified"),
                "connected_at": leg.get("connected_at"),
                "duration_sec": self._leg_duration(leg, now),
                "quality_flag": None, "max_packet_loss_pct": None,
                "attempts": leg.get("attempts"),
                "error": leg.get("error"),
                "note": leg.get("note"),
                "suggested_action": {
                    "action": (None if leg.get("state") == "connected"
                               else "redial"),
                    "label": ("Connected" if leg.get("state") == "connected"
                              else "Re-dial — have Pexip call the site again"),
                    "why": ("In the conference"
                            if leg.get("state") == "connected"
                            else "An external site joins by Pexip dialling "
                                 "out to it"),
                    "blocked_reason": "external participant",
                },
                "history": None,
                "external": True,
                "destination_label": site.get("label"),
                "dial_direction": leg.get("dial_direction") or "pexip",
                # An external leg in the class twice.
                "stacked_calls": leg.get("stacked_calls") or [],
                # A Zoom far end Pexip dials: whether Zoom has it in.
                "zoom_far_end": leg.get("zoom_far_end") or [],
            })


        # What this class's rooms dial, via the shared resolver so it agrees
        # with the scheduler. A bridged class resolves to `vmr`. A deleted
        # registry row resolves to an empty destination, labelled only when
        # there is one. Resolved before readiness, which needs it.
        destination, destination_kind, _ = resolve_series_destination(
            occ, external_rooms)
        room = registry_row(external_rooms, occ.get("external_destination_id"))

        readiness = compute_class_readiness(
            participants=participants,
            vmr_alias=occ["vmr_alias"],
            # So a room that joined it reads as connected, not busy elsewhere.
            destination=destination,
            fleet=fleet,
            config_devices=self.config.devices,
            known_vmr_aliases=self.known_vmr_aliases,
            dialout_probes=(probes if probes is not None
                            else self.db.fleet.latest_dialout_probes()),
            registered_aliases=self.registered_aliases,
            # A direct-external class gets room-side checks only; a bridged
            # one keeps the VMR check.
            destination_kind=occ.get("destination_kind"),
            external_mode=occ.get("external_mode"),
            dial_direction=self.config.dial_direction,
            handoffs=compute_handoffs(occ, starts, occurrences, external_rooms, tz),
            # Probe timestamps are host-local observations, not class times.
            now=now.astimezone().replace(tzinfo=None),
            pexip_configured=self.pexip_configured,
        )

        from .fallback import readiness as fallback_readiness
        if room_pair:
            connected = [leg["device_name"] for leg in legs if leg["leg_state"] == "connected"]
            readiness.update(ready=len(connected) == 2, connected_rooms=connected,
                             reasons=[] if len(connected) == 2 else ["Both fallback room legs are not connected"])
        elif occ["session_id"] is not None:
            # A poll may still describe a previous call to this destination.
            # Once this class owns a session, its own legs must also confirm
            # joins. Keep independent DOWN, busy or idle poll evidence intact.
            connected = [name for name in readiness["connected_rooms"]
                         if legs_by_room.get(name, {}).get("state") == "connected"]
            readiness["connected_rooms"] = connected
            for room_status in readiness["rooms"]:
                room_status["in_class_call"] = room_status["device_name"] in connected
            unconfirmed = [name for name in participants if name not in connected]
            if unconfirmed:
                readiness["ready"] = False
                readiness["reasons"].append(
                    "Current class calls are not confirmed connected: " + ", ".join(unconfirmed))
        return {
            "occurrence_id": occ["occurrence_id"],
            "name": occ["name"],
            "date": occ["date"],
            "status": occ["status"],
            "vmr_alias": occ["vmr_alias"],
            "destination": destination,
            "destination_kind": destination_kind,
            "destination_label": (describe(destination, destination_kind)
                                  if destination else None),
            "external_room": room["name"] if room else None,
            "starts_at": starts.isoformat(),
            "ends_at": ends.isoformat(),
            "start_time": occ["start_time"],
            # The occurrence's end instant, which includes any extension.
            "end_time": ends.astimezone(tz).strftime("%H:%M"),
            "scheduled_end_time": occ["end_time"],
            "extended_by_sec": int(occ.get("extended_by_sec") or 0),
            "extension_cap_sec": EXTENSION_CAP_SEC,
            "running": starts <= now <= ends,
            "session_id": occ["session_id"],
            "session_state": (session or {}).get("state"),
            "transport": (recorded or {}).get("transport", "normal"),
            "fallback": fallback_readiness(self.config, occ, recorded),
            "legs": legs,
            "readiness": readiness,
            "closed_rooms": closed,
            "closure_note": occ.get("closure_note"),
        }

    @staticmethod
    def _external_sites(occ):
        # Objects only: one malformed entry must not take the board down.
        return [site for site in
                (parse_json_list(occ.get("external_sites") or "[]") or [])
                if isinstance(site, dict)]

    def _board_external_sites(self, occ, legs_by_room):
        """The non-codec participants to show, as {site, destination, label}.

        From the series column (the plan, available before the bell) and
        from the call log (what was actually dialled, including a bridged
        class's far end, which never reaches the column). The column wins on
        a name in both.
        """
        sites = []
        seen = set()
        for site in self._external_sites(occ):
            name = site.get("site")
            if name:
                seen.add(name)
            destination = site.get("destination")
            sites.append({
                "site": name,
                "destination": destination,
                # Labelled only when there is a destination; the row renders
                # either way.
                "label": (describe(destination, KIND_EXTERNAL)
                          if destination else None)})

        for name, leg in legs_by_room.items():
            if not leg.get("external") or name in seen:
                continue
            # Both leg sources already carry the label.
            sites.append({"site": name, "destination": None,
                          "label": leg.get("external_label")})
        return sites

    def _board_legs(self, session_id, session):
        """Per-room leg state, from the live session or else the call log
        (the session is in memory only while open)."""
        if session is not None:
            return {leg["device_name"]: leg for leg in session.get("legs", [])}
        if session_id is None:
            return {}
        legs = {}
        for row in self.db.calls.session_legs(session_id):
            legs[row["device_name"]] = {
                "device_name": row["device_name"],
                "state": row["state"],
                "attempts": row["attempts"],
                "redials": row["redials"],
                "pexip_verified": bool(row["pexip_verified"]),
                "connected_at": row["connected_at"],
                "error": row["last_error"],
                "note": row["note"],
                "max_packet_loss_pct": row["max_packet_loss_pct"],
                "quality_flag": row["quality_flag"],
                # The keys the live snapshot carries for an external leg, so
                # a far end still shows after a restart or session close.
                "external": bool(row["external_destination"]),
                "external_label": (describe(row["external_destination"],
                                            KIND_EXTERNAL)
                                   if row["external_destination"] else None),
                "dial_direction": row.get("dial_direction"),
                "peer_role": row.get("peer_role"),
                "peer_destination": row.get("peer_destination"),
            }
        return legs

    @staticmethod
    def _leg_duration(leg, now):
        connected_at = leg.get("connected_at")
        if not connected_at or leg.get("state") != "connected":
            return None
        try:
            started = datetime.fromisoformat(connected_at)
        except ValueError:
            return None
        if started.tzinfo is None or started > now:
            return None
        return int((now - started).total_seconds())
