# Configure a two-room site

The example uses **Applegate Studio** and **Hilltop Studio**. Both appear in the root config, the class participant list and the baseline manifest. All files here are for offline review. The browser sandbox generates its own disposable data.

## Follow one class

1. Open [the example config](../sentinel_config.example.json). The two rooms belong to different districts. They use documentation addresses and monitoring is off.
2. Find the paused Astronomy class in [classes.csv](schedule/classes.csv). Its participants use the exact device names. Alias 88001 matches [rooms.csv](schedule/rooms.csv). The [outside destination](schedule/outside_destinations.csv) demonstrates a separate SIP contact.
3. Compare the [district closure](schedule/no_school_days.csv) with the [single cancellation](schedule/cancellations.csv). The first uses the school name. The second uses the stable class key.
4. Inspect [EXPORTED_FROM.json](schedule/EXPORTED_FROM.json). Its fingerprint covers all five CSVs. Always start a real edit from a fresh site export. Applying these sample files to an existing database could retire live classes.
5. Compare [Applegate](codec_configs/applegate_studio.txt) and [Hilltop](codec_configs/hilltop_studio.txt) with the [manifest](codec_configs/_manifest.json). These are short synthetic excerpts. Generate real baselines from your own devices and store them privately.
6. The [tutoring week](schedule/tutoring/week.example.csv) demonstrates one tutor and two sessions. The meeting number is a parser fixture. Do not dial it. Tutoring uses its own import process.

Follow [Verify the examples](../README.md#verify-the-examples) from the source folder with the demo dependencies installed. The check imports the five CSVs into an in-memory database and verifies the export, fingerprint, codec snapshots and tutoring sessions.

## Prepare a private installation

Keep a separate access-controlled site directory outside this source tree. In a portable installation the active config sits next to dl_sentinel.py. Use your site's secret management procedure and avoid pasting credentials into chat, logs or Git.

| Example or setting | What to customize |
|---|---|
| [sentinel_config.example.json](../sentinel_config.example.json) | Copy privately as sentinel_config.json. Replace both devices or remove unused entries. Set time zone, school hours, unique names, addresses, credentials, SIP URIs and monitoring. Review call direction and scheduling before enabling either. |
| web | Generate the session key and API token independently. Replace the admin hash with the output from the password tool below. Use scoped tokens for automation. |
| pexip and zoom | Remove unused integrations. If used, supply your own server, location and account credentials. Review TLS trust and account permissions. |
| fleet_policy, http_feedback and connection_types | Replace the sample rules with local policy. Remove inapplicable entries. Internal classes use the key local. |
| [Closing sources](../sentinel/closings/profile.example.json) | Save a private copy, replace every feed and district mapping, set DL_SENTINEL_CLOSINGS_PROFILE to its absolute path, then restart. Review closings.names overrides. Off is the default. Shadow mode only reports suggested changes. |
| [.mcp.example.json](../.mcp.example.json) | Copy to a local client configuration. Set DL_SENTINEL_BASE_URL and DL_SENTINEL_TOKEN through your client. The template points to loopback. |
| schedule/ and codec_configs/ | Export your own schedule and capture your own baselines. Keep real student and device data in private storage. |
| DL_SENTINEL_RELEASE_REPO | Optional trusted owner/repository for the upgrade client. Leave unset to use local builds. |

For a first installation, follow the [Windows credential and validation steps](../docs/one_pager.md#3-generate-credentials). Review settings offline. The real service checks paused devices daily and can resume monitoring automatically. The server refuses the example web credentials at startup and on reload.
