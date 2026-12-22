"""Stale-safe exact-participant Pexip mutations for the agent API."""

import hashlib
import json
from datetime import datetime, timezone

from .codec_fixes import ApplyRefusedError, StalePlanError

IDENTITY_FIELDS = ("id", "conference", "display_name", "call_uuid",
                   "source_alias", "destination_alias", "remote_alias",
                   "remote_address")


def _identity(participant):
    return {key: participant.get(key) for key in IDENTITY_FIELDS}


def _fingerprint(participant):
    raw = json.dumps(_identity(participant), sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def prepare_participant_hangup(client, participant_id):
    participant_id = str(participant_id)
    matches = [row for row in client.participants_all()
               if str(row.get("id")) == participant_id]
    if len(matches) != 1:
        raise ApplyRefusedError(
            f"expected exactly one live participant id {participant_id!r}; found {len(matches)}")
    participant = matches[0]
    return {"kind": "participant_hangup",
            "prepared_at": datetime.now(timezone.utc).isoformat(),
            "participant": participant,
            "baseline": _fingerprint(participant)}


def apply_participant_hangup(client, plan):
    if plan.get("kind") != "participant_hangup":
        raise ValueError("not a participant hangup plan")
    participant_id = str(plan.get("participant", {}).get("id"))
    matches = [row for row in client.participants_all()
               if str(row.get("id")) == participant_id]
    if len(matches) != 1:
        raise StalePlanError(
            f"participant {participant_id!r} is no longer exactly present")
    if _fingerprint(matches[0]) != plan.get("baseline"):
        raise StalePlanError(
            f"participant {participant_id!r} changed since prepare")
    client.disconnect_participant(participant_id)
    remaining = [row for row in client.participants_all()
                 if str(row.get("id")) == participant_id]
    if remaining:
        raise ApplyRefusedError(
            f"participant {participant_id!r} still present after disconnect")
    return {"participant_id": participant_id, "disconnected": True}
