# Operator-triggered two-room fallback

Room-pair fallback changes one live occurrence's transport. It preserves the
series, occurrence destination, destination kind and original call history.
Only the selected caller dials. Sentinel records a separate call ID on each
room and checks exact peer addresses and incoming/outgoing direction.

The feature is disabled unless `fallback.enabled` is true and the two actual
open rooms have an explicitly configured route. An occurrence with an expected
outside participant, any external leg, fewer or more than two rooms, or an
unfinished start is refused. Do not change the outside-participant field merely
to make a class eligible.

Example configuration for a **synthetic rehearsal**, with placeholders that must
be replaced by reviewed room names and actual prerequisite evidence:

```json
"fallback": {
  "enabled": false,
  "routes": [{
    "caller": "Room A",
    "callee": "Room B",
    "path": "registrar",
    "network_verified": false,
    "listen_port_verified": false,
    "verified_at": "",
    "evidence": ""
  }]
}
```

`registrar` derives both peer identities from the rooms' configured SIP
addresses. It requires a working registrar and verified delivery to the callee.
It does not provide registrar-down operation. `direct` derives peer addresses
from the rooms' configured IP addresses and additionally requires explicit
verification that SIP ListenPort delivery to the callee works. ListenPort Off
does not permit an assumption that direct IP calling will work. The callee must
have auto-answer configured. Sentinel changes none of these settings.

Set a verification flag only after a separately authorized network rehearsal.
Every verified flag requires an evidence note and a YYYY-MM-DD verification
date. Reverify after changing addresses, routing, registration or codec
settings. Check what each codec reports as its peer address; an unexpected
identity remains unverified, even if media appears to be working. The synthetic
tests establish application behavior, not real routing, media, TC7/CE firmware
compatibility or registrar-down readiness.

On the Class Board, choose **Review room-pair fallback**. Review the caller,
callee, exact addresses, path and prerequisite evidence. Confirmation consumes
a plan that expires after two minutes. Changed occurrence data, configuration
or observed call identities require a new plan. Duplicate plans are refused.
The board waits for the background job's completed result; acceptance alone
does not mean the rooms connected.

The transition reserves both rooms, completes exact owned-call cleanup, then
places one outbound call. Unconfirmed cleanup prevents the new call. A partial
connection remains visible with each room's outcome. Fallback does not
automatically activate, redial, or switch back after a drop. Use **Retry room
pair** after reviewing a new plan, or **Return to normal** to restore the
scheduled destination after successful owned cleanup. Per-room redial and
Pexip pull-in controls are unavailable while this transport is selected.

End class and the bell end the current transport, including when End waited
behind a transition. Restart restores transport, roles and call identities.
Paused live classes remain visible and reach normal bell cleanup; their future
occurrences remain paused. A missing call ID, unreadable room or failed hangup
must be investigated rather than reported as a confirmed disconnect.
