# Call ownership during reload and shutdown

Each new call captures one settings generation with its matching Pexip client.
Its dial, verification, recovery, quality reads and cleanup keep that snapshot.
Changing a room address or Pexip node applies to future sessions. Zoom far-end
room identity uses the session's captured SIP URI; current Zoom account access
and monitoring policy still govern whether its meeting can be inspected.

New call records store a nonsecret `origin_runtime` identity: the room endpoint,
SIP identity digest and Pexip node endpoint. Passwords, raw SIP URIs, URL credentials, query strings and
tokens are excluded. On restart, an origin that is missing or differs from the
current configuration is left as unconfirmed cleanup. Sentinel does not infer
historical endpoints from current settings. An older database therefore keeps
NULL origins, and any surviving legacy call without that evidence needs an
operator to inspect and end it at the original endpoint.
The origin record is internal and is excluded from occurrence API responses.

End and per-room controls use exact owned IDs. A failed exact command never
widens to DisconnectAll. New room or conference ownership is refused while a
cleanup command is being dispatched; retry after that cleanup finishes. When
a newer owner was already admitted, old cleanup preserves its calls and does
not end their conference. Endpoint identity matters: a reused local CallId at
a different endpoint is a different call. A legacy request containing only
room names or a destination remains unconfirmed and requires manual cleanup.

Stopping the service closes worker admission before draining work. A timed-out
stop keeps the old worker tracked. Enabling a periodic loop while it is still
stopping queues one restart after the loop and its worker pool finish. A later
disable cancels that queued restart. Shutdown never silently starts a second
producer beside one that has not drained.
