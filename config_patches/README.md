# Config patches

One JSON file per release that changes `sentinel_config.json`, named for
the release (`2.12.0.json`). An agent-driven upgrade (#551, runbook §23)
applies every patch newer than the running version, in order, while the
service is stopped, then runs `--check-config`; a failure restores the
backup. The upgrade's dry run shows the resulting changes with secrets
masked.

Ops: `add_if_absent`, `set`, `remove`, `rename` (`"to"`), `upsert_device`
(`"name"`, `"fields"`), `remove_device` (`"name"`). Paths are dotted keys.

A string value that is exactly `${laptop:<path>}` is filled from the
laptop's `sentinel_config.json` (the real fleet config); `${generate:hex32}`
is generated on the server. A value the laptop does not have is a flag in
the dry run, and the agent stops and asks.

Write patches so they are safe to apply to any server at or below the
previous release: prefer `add_if_absent` over `set`.
