"""Agent-driven upgrades of prod (#551).

A laptop agent stages a release package on the running service, which
dry-runs it; on the go-ahead the service starts the "DL Sentinel Updater"
scheduled task, and tools/remote_upgrade.py (from the staged package)
stops the service, backs up code, config and database, swaps the code,
applies config patches, starts the service, checks /healthz and restores
the backup if the new build does not come up healthy.

Standard library only: the updater runs from a staged package before any
of the service's dependencies are known to work.
"""
