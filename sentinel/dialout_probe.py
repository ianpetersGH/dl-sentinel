"""Dial a room from Pexip to find out whether it can be rung; the only path to VERIFIED.

It rings a real classroom: refuse while anything is live, correlate by the
participant id `dial_out` returns, and always tear down what it started.
"""

import time
from datetime import datetime, timezone

PROBE_CONNECTED = "connected"          # participant reached the room
PROBE_STUCK_CONNECTING = "stuck"       # accepted, stranded in `connecting`
PROBE_NO_PARTICIPANT = "no_participant"  # accepted, nothing ever appeared
PROBE_REFUSED = "refused"              # the API rejected the dial itself
PROBE_ERROR = "error"                  # the probe could not complete


# Clears a healthy room's ~2 s answer with room to spare.
OBSERVE_SEC = 30
POLL_SEC = 1


def classify(seen_participant, connected):
    """The verdict; stuck-connecting and never-appeared stay distinct signatures."""
    if connected:
        return PROBE_CONNECTED
    if seen_participant:
        return PROBE_STUCK_CONNECTING
    return PROBE_NO_PARTICIPANT


def is_connected(participant, room_ip=None):
    """True once `connect_time` is set and, if `room_ip` is given, the address matches."""
    if not participant:
        return False
    if not participant.get("connect_time"):
        return False
    return not (room_ip and participant.get("remote_address") != room_ip)


class DialoutProbe:
    """One dial, watched to a verdict and cleaned up afterwards."""

    def __init__(self, pexip, codec_client=None, db=None, log=print,
                 observe_sec=OBSERVE_SEC, sleep_fn=time.sleep):
        self.pexip = pexip
        self.codec_client = codec_client
        self.db = db
        self.log = log
        self.observe_sec = observe_sec
        self.sleep = sleep_fn

    # -- preconditions -------------------------------------------------

    def node_is_idle(self):
        """Nothing live anywhere on the node (node-wide, not per conference)."""
        return not self.pexip.participants_all()

    def codec_is_idle(self, device):
        """(idle, detail): the room is answering and in no call; unreachable is not idle."""
        if self.codec_client is None:
            return True, "codec not checked"
        try:
            xml, _proto, _latency = self.codec_client.fetch_status_xml(device)
            status = self.codec_client.parse_status(xml)
        except Exception as e:
            return False, f"codec unreachable: {e}"
        calls = status.get("calls") or []
        if calls:
            return False, f"codec is in {len(calls)} call(s): {calls[0].get('remote')}"
        return True, "codec idle"

    def codec_calls(self, device):
        """What the room says it is doing, or None if it cannot be asked."""
        if self.codec_client is None:
            return None
        try:
            xml, _proto, _latency = self.codec_client.fetch_status_xml(device)
            status = self.codec_client.parse_status(xml)
            return status.get("calls") or []
        except Exception:
            return None

    # -- the dial ------------------------------------------------------

    def run(self, device, conference, role="guest",
            display_name="DL Sentinel readiness probe"):
        """Dial `device` into `conference`, classify, clean up, record; always tears down."""
        destination = (device.sip_uri or "").strip()
        result = {"device_name": device.name, "destination": destination,
                  "conference": conference, "participant_id": None,
                  "outcome": None, "detail": "", "codec_calls": None}

        try:
            pid = self.pexip.dial_out(conference, destination, role=role,
                                      remote_display_name=display_name)
        except Exception as e:
            # A rejected dial says nothing about the room; recorded as REFUSED.
            result.update(outcome=PROBE_REFUSED, detail=str(e)[:400])
            self.log(f"  REFUSED: {e}")
            self._record(result)
            return result

        result["participant_id"] = pid
        self.log(f"  accepted, participant_id={pid}")

        try:
            seen, connected, states = self._observe(pid, device)
            result["outcome"] = classify(seen, connected)
            result["detail"] = "; ".join(states)
        except Exception as e:
            result.update(outcome=PROBE_ERROR, detail=f"observation failed: {e}")
            self.log(f"  ERROR during observation: {e}")

        # On a failure, the codec's own call list shows whether an INVITE arrived.
        result["codec_calls"] = self.codec_calls(device)

        self._teardown(pid)
        self._record(result)
        return result

    def _observe(self, pid, device):
        """Poll our participant until it connects or the poll budget (paced by `sleep`) runs out."""
        room_ip = (device.ip or "").strip()
        seen, connected, states = False, False, []
        for _ in range(max(1, int(self.observe_sec / POLL_SEC))):
            p = self.pexip.get_participant(pid)
            if p is not None:
                seen = True
                state = (f"service_type={p.get('service_type')} "
                         f"addr={p.get('remote_address')!r} "
                         f"connect_time={p.get('connect_time')!r}")
                if state not in states:
                    states.append(state)
                    self.log(f"    {state}")
                if is_connected(p, room_ip):
                    connected = True
                    break
            self.sleep(POLL_SEC)
        if not seen:
            states.append("participant never appeared")
        return seen, connected, states

    def _teardown(self, pid):
        """Disconnect only the leg this probe created; never raises."""
        try:
            self.pexip.disconnect_participant(pid)
        except Exception as e:
            self.log(f"  teardown FAILED for {pid}: {e} — check the node")
            return
        for _ in range(15):
            try:
                if self.pexip.get_participant(pid) is None:
                    self.log("  torn down")
                    return
            except Exception as e:
                self.log(f"  teardown unconfirmed for {pid}: {e}")
                return
            self.sleep(1)
        self.log(f"  WARNING: participant {pid} still present after teardown")

    def _record(self, result):
        if self.db is None:
            return
        self.db.fleet.record_dialout_probe(
            result["device_name"], datetime.now(timezone.utc).isoformat(),
            result["outcome"], participant_id=result.get("participant_id"),
            destination=result.get("destination"),
            detail=(result.get("detail") or "")[:1000])
