# Simulated school-day qualification

`tests/test_simulated_school_day.py` runs a dated school day through the real
SQLite stores, materializer, scheduler, call orchestrator, worker threads, and
Zoom evidence client. It uses four TEST-NET rooms, fake codec/Pexip/Zoom
transports, a virtual clock, and a file-backed scratch database. It never starts
the service or contacts a room, Pexip node, or Zoom. Unexpected socket connections
fail the test. Worker races use Events instead of timing assumptions.

Run it from the checkout:

```sh
PYTHONPATH=tests python3 -m unittest test_simulated_school_day
```

The no-Pexip timeline checks these outcomes together:

| Time | Event | Required result |
| --- | --- | --- |
| 08:00 | Materialize a district delay, dated cancellation, and next-day closure | A room-only pair loses quorum; a class with a real outside teacher retains its one open room; cancelled/closed classes do not dial |
| 08:30 | Start the shortened outside class alongside a paused inbound class | Only the open scheduled room dials; the paused class remains paused |
| 09:00 | Start three rooms in an account-owned Zoom meeting | Actual codec call ownership is recorded |
| 09:02–09:05 | Joined, waiting, absent, unavailable, then paginated joined rosters | Each room keeps its own evidence; unavailable data becomes unknown |
| 09:10 | One room drops, then reconnects | Exactly one drop and one redial are retained; unobserved quality remains NULL |
| 09:15–09:30 | Pause the live series and reopen the database | The active class survives restart without duplicate calls or lost drop evidence |
| 09:45 | Bell handoff races an operator End using a held hangup and Events | The next class owns its reused call IDs; a stale End cannot hang it up |
| 11:00 | Reload a synthetic configuration with changed codec and Zoom credentials | The next class receives the new codec credentials; the prior runtime snapshot and schedule remain unchanged |
| 13:00 | Hold an admitted dial across a second real config reload | Both rooms dial, verify, sample quality, and later clean up with the admitted credentials; a future session uses the replacement credentials |
| 13:00–13:20 | Review room-pair fallback, lose one peer, restart, then explicitly return to normal | Exactly one outbound pair dial owns two distinct IDs; pair mode makes no Zoom requests, retains the drop without redial, and cleans only the remaining peer before returning |
| 13:45 | End the afternoon class | The scheduled destination and all three transport-session histories remain available |
| 15:00–15:35 | Final class has one refused bell hangup, then restart and retry | The ended class retains cleanup ownership; no redial occurs; retry targets only the unconfirmed leg |

The dual-run case provisions and runs an existing VMR and a bridged external
class, then hands rooms to a direct Zoom class. The direct class neither queries
Pexip for its room ownership nor tears down a conference. Historical occurrence
destination snapshots remain intact.

Room-pair mode is enabled only inside the synthetic fixture with a documented
registrar route, verified reachability, and auto-answer on the receiving room.
It never changes room settings. The full timeline ends with two observed drops
retained in history and no unconfirmed call owners.
The fake codec stores calls by physical endpoint, independent of display names.

A combined-dependency check creates bound migration clients while the live
monitor holds the same account context. They reuse its OAuth token through the
shared coordinator, without sharing a mutable live configuration wrapper.

This proves deterministic control, persistence, and evidence behavior. It does
not prove real media quality, production network reachability, Zoom capacity,
or Windows process behavior. The Windows upgrade qualification is separate.
The release gate reruns this test on the final combined release commit.
