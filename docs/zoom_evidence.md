# Zoom evidence

These contracts are tested with fake transports. They
do not establish a real codec's CRC identity or production account capacity.

## Shared requests

The class monitor, tutoring monitor and meeting operations share account
quota state. OAuth tokens remain specific to the account and app credentials;
changing the secret creates a new token state. Token refresh is serialized,
and a late 401 cannot invalidate a token another caller already refreshed.
No request body, bearer token or client secret is placed in the coordination
status. Retired client contexts are weakly held and can be released.

Zoom's [rate-limit contract](https://developers.zoom.us/docs/api/rate-limits/)
groups account-wide traffic by category, with a shared daily pool for Heavy
and Resource-intensive reads. Sentinel starts with the published categories
for its supported routes and honors `X-RateLimit-Category` responses. A 429
sets a monotonic deadline for the affected category. Heavy Dashboard/report
backoff does not stop Light meeting reads or another account. OAuth has its
own gate. Retry-After seconds, ISO/HTTP dates and X-RateLimit-Reset are
supported; invalid headers use 60 seconds, and the deadline is bounded to
seven days. Callers receive `ZoomRateLimited`; no worker sleeps waiting for
the quota and no write is automatically retried after a transport failure.

Existing callers still retry once on an explicit 401. A create request whose
reply is lost is an ambiguous remote result, not permission to send a second
POST. The migration workflow must reconcile that result before proceeding.
Per-host create/update limits and limits imposed by other apps still apply;
the coordinator reacts to responses, it does not reserve Zoom capacity.
A stated 100/day host limit, or a write 429 without enough quota metadata,
gates that host's creation calls. It does not stop unrelated meeting reads
or another host's creation. A stated account QPS limit still gates the whole
category. An update without a known host is conservatively scoped to its
meeting, so it cannot claim to coordinate that host's other meeting IDs.

## Complete observations

Every paginated list must finish with no next-page token before its records
are returned. A repeated token, more than 20 pages, missing/non-list records,
failed later page or invalid successful JSON response raises unavailable
evidence. A partial list cannot prove that a room or student was absent.
Tutoring still removes personal participant fields before returning records
to its monitor. Each test transport/clock context is isolated from the
production client context.

## Join evidence

The account check is `GET /meetings/{id}` with a matching returned ID.
Past-instance lists do not establish ownership; missing meeting-read scope
is unavailable/unauthorized evidence, never proof of an outside account.
Tutoring uses the same check before current and past-instance observations.

| State | What it establishes |
|---|---|
| `in_class` | One uniquely identified room has `in_meeting` status. |
| `waiting_room` | One uniquely identified room has `in_waiting_room` status. |
| `absent` | A complete live roster has no remaining SIP caller that could be the room. |
| `not_started` | No live meeting is observed and none was seen in this process for this leg; a host lobby is an inference, not observed host state. |
| `not_live` | A previously observed live meeting is gone, or it disappeared during the roster read. |
| `account_external` | The authenticated ownership read says the meeting is outside the account. |
| `unauthorized` | Required Zoom scope/access is unavailable. |
| `unknown` | Evidence is incomplete, unavailable or ambiguous. |

Unknown and scope states have an informational badge and never raise a
room-failure alert. They replace stale successful evidence. A warning is
resolved when its evidence becomes unavailable without claiming the room
recovered. Equal counts of unidentified callers and rooms do not prove who
joined. Duplicate identities, unknown statuses and unsupported device records
remain unverified. Full SIP URI, unique alias and exact normalized room name
are the supported hints; no arbitrary substring or digit-prefix matching.

`sentinel.sip_identity.zoom_call_matches` compares exact meeting IDs in
recognized CRC SIP/SIPS forms. It accepts a regional Zoom CRC host, optional
port/transport, angle brackets and omitted dial credentials. It rejects bare
IDs, other hosts and unsupported syntax. This helper's integration into
per-leg ownership is reviewed with the class-engine changes.

## Sanitized capture fixtures

During an operator-initiated capture, retain the original capture privately and
create a JSON object with `rooms` (`name`, `sip_uri`, `remote_number`) and
`participants` (the Dashboard records). Run only on that saved capture:

```sh
python tools/zoom_identity_fixture.py /path/to/capture.json > /path/to/sanitized.json
```

The tool never contacts a room or Zoom. It removes known non-SIP client records,
personal fields and dial credentials. Unknown device types retain only a minimal
marker so incomplete evidence stays incomplete; room names, aliases and private hosts
become consistent pseudonyms. Unsupported URI shapes are replaced, so retain
and inspect the private original locally before claiming a new supported
shape. Add approved sanitized fixtures with the capture's software/version,
route, observed state and reviewer notes. Sanitization does not validate
the capture's authenticity or establish operational readiness.

## Remaining operational evidence

Peak/twice-peak fake API results measure software traffic and contention only.
They do not verify real Zoom limits, media quality or room connector ports,
a codec's real RemoteNumber and Zoom SIP identity, both-screen content,
waiting-room behavior or registrar routing.

Incomplete tutoring meeting times, instance entries or participant records raise
an unavailable observation before any anonymous segments leave the minimization
boundary. Only known waiting-room records are excluded from together time. A
missing report roster is retryable unavailable evidence, never an empty report.
For class rosters, only documented non-SIP client types are excluded; a new or
unknown device type makes identity evidence incomplete. Sanitized captures keep
departure semantics with a fixed placeholder leave time and retain unknown-device
markers, without names or student fields. Device types follow the
[Zoom API reference](https://developers.zoom.us/docs/api/accounts/).
