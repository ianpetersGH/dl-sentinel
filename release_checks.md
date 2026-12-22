# Release checks for 2.17.3

- Run the full tests, lint, coverage and Windows upgrade drill using synthetic data.
- Verify that distribution archives exclude active site data and require new credentials.
- Use a test installation with a known backup and verify that /healthz responds promptly.
- Check the initial maintenance heartbeat. Backup verification runs on later passes.
  A reported backup is provisional until backup.verified is true.
- Restart and confirm the results persist for unchanged backups. Replace a test backup
  and confirm that its old verification result is discarded.
- Rehearse restore and rollback before using the build on a managed network.
