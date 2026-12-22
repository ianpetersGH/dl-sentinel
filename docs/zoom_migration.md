# Reviewed Zoom migration

The Schedule page's **Move a class to Zoom** panel migrates a room-to-room VMR
class or a bridged Zoom class to direct room joins. It keeps the same series
identity, dates, times, rooms, pause state and cancellation rules. The external
destination stays `kind: external`, including meetings owned by our account.
Set **An outside participant is expected** from the actual attendees: a Zoom
meeting containing only our rooms is false. Meeting ownership does not decide
whether a genuine far end counts during a closure or delay.

1. Choose the class, an existing recurring meeting or a licensed host/topic for
   a new recurring meeting, and the outside-participant choice. Existing Pexip
   outside dial-out sites require an explicit readiness acknowledgement. They
   will need to join Zoom; Sentinel will stop dialing those sites through Pexip.
2. Review the prior and proposed schedule, destination and warnings. Preparing
   saves a journal but does not create a meeting or change the schedule. Reuse
   reads the meeting through Zoom to verify account access and room settings.
3. For a new meeting, **Create Zoom meeting** commits an intent before its POST.
   The returned meeting ID, room dial string, settings and warnings become a
   second review. **Switch class** writes the destination and series together.
   A matching registered room dial string is reused. No VMR is deleted.
4. **Review rollback** shows the previous schedule. **Restore prior schedule**
   restores that snapshot. Zoom meetings and any new destination records remain
   in the journal and registry for deliberate operator cleanup.

A live occurrence, an unfinished owned call, an edited series, a stale whole
schedule fingerprint, or changed meeting settings prevents an unsafe switch.
After a stale refusal, **Refresh migration plan** reads the meeting again and
shows a new exact plan. It reuses any known created meeting. Repeating an
already completed apply or rollback returns the saved outcome without another
operation. Materialization is requested only after the database commit;
routine provisioning failures remain visible in existing status/alerts. An
unexpected follow-up exception is reported as a committed schedule with an
incomplete follow-up, not as a rollback.

The reviewed account and credential generation are bound before each Zoom
operation; a configuration reload cannot redirect an admitted create/read to
another account. A changed context requires explicit refresh and review.
Before creation, refresh can select the newly configured account. After any
remote resource may exist, recovery and refresh require the originating account;
restore that account first. Same-account credential rotation can be adopted by
explicit refresh or reconciliation. The original account context remains in the
journal, including after rollback. Credential secrets are never stored there.

## Interrupted creation and recovery

The migration reference survives restart in `zoom_migrations`. **Find saved
migrations** recovers references, including from another browser; **Load older
migrations** reads previous pages. The API and MCP expose the same journal.
A browser also remembers its latest reference. A `creating` or `uncertain` record means the POST may have reached
Zoom even when no result reached Sentinel. **Never repeat that create.** Read
the host's Zoom account and use **Use recovered meeting** with the exact ID.
Alternatively, after checking the account, explicitly confirm that no meeting
was created; only then can a separate migration create again. Recovery is
refused while this process still has a migration operation in flight.

If a local write fails after creation, the known meeting remains recorded and
the schedule/destination transaction rolls back. Retrying the current reviewed
switch uses that meeting. A failure before the result could be stored remains
uncertain and requires meeting-ID reconciliation. Abandonment is permitted only
before a create, or after a known result; it never hides an uncertain resource.
Journal events, prior refreshed plans and remote results are retained. There is
no automatic meeting deletion or journal pruning. Inspect account usage before
any separately approved cleanup of retained meetings or destinations.

Rollback refuses a changed series or missing/changed original destination.
An unrelated schedule edit requires a new rollback review; it is never silently
overwritten. Existing call history remains. New occurrences snapshot their
VMR alias, destination kind/ID/mode, outside sites and outside-participant flag.
Legacy destination snapshots are marked `destination_snapshot_source:
legacy_series`: they freeze the series metadata available at upgrade, not an
invented historical observation. `call_sessions.destination` remains the
authoritative dialled destination whenever a session recorded one.

## API and MCP

The API prefix is `/api/schedule/zoom-migrations`. Every write uses ordinary
authenticated operator controls. Plans contain privileged room dial strings
and passcodes and must not be granted through tutoring-only access.

| API | MCP tool | Body |
| --- | --- | --- |
| `GET /` | `zoom_migration_list` | Optional `limit` (1–200, default 100) and `before` cursor. Returns newest references first and `next_before` for the next page. API uses query parameters and no trailing slash. |
| `POST /prepare` | `zoom_migration_prepare` | `series_id`, explicit boolean `outside_participant_expected`, and exactly one of `meeting_id`, `reuse_destination_id`, or `create: {host_email, topic, recurring: true}`. Optional `destination_name`, `outside_sites_ready`. |
| `GET /<token>` | `zoom_migration_status` | Token only. Returns state, plan, recovery and retained resource details. |
| `POST /<token>/apply` | `zoom_migration_apply` | Exact returned `plan`; `acknowledge_warnings: true` when warnings are present. |
| `POST /<token>/reconcile` | `zoom_migration_reconcile` | Recovered `meeting_id`, or explicit `no_meeting_created: true` after account inspection. |
| `POST /<token>/refresh-plan` | `zoom_migration_refresh_plan` | Token only; returns a new plan for review. |
| `POST /<token>/rollback-plan` | `zoom_migration_prepare_rollback` | Token only; returns `rollback_plan` for review. |
| `POST /<token>/rollback` | `zoom_migration_rollback` | Exact `rollback_plan` as `plan`. |
| `POST /<token>/abandon` | `zoom_migration_abandon` | Token only; retains known resources for cleanup. |

Named API credentials require both `schedule.read` and `zoom.read` for
list/status; both `schedule.write` and `zoom.read` for prepare/reconcile/refresh;
all three of
`schedule.write`, `zoom.read`, and `zoom.write` for apply; and `schedule.write`
plus `zoom.read` for rollback review, rollback and abandon. Every journal
response may contain retained meeting credentials. Write scopes do not imply read
scopes. The legacy operator credential retains access; tutoring-only browser
roles and credentials receive no migration access.

MCP puts `token` beside the body fields. Successful calls return HTTP 200 and
the durable state; read `state`, warnings and recovery instructions rather than
treating 200 as proof that a class switched. Invalid input is 400; stale,
conflicting or unsafe transitions are 409. Zoom read errors retain the existing
404/429/502/503 meanings. An uncertain create returns its recovery record and
does not claim success or failure at Zoom.

All implementation evidence uses fake Zoom transports and disposable databases.
