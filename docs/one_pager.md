# First installation on Windows

This guide is for the **Windows x64 portable package**. It includes Python 3.11, the application and its dependencies. To explore without a device, use the source download and the sandbox in its root README. To build the portable package from source, see [Windows deployment](windows_deployment_guide.md).

**Already running DL Sentinel?** Stop here. Extract the new package separately and follow [the upgrade procedure](runbook.md#15-upgrading-to-a-new-package). Extracting over an existing install can overwrite credentials and device settings.

## 1. Prepare the host

Use an access-controlled Windows machine on a private management network. The launcher listens on **all interfaces** on TCP 8090 using plain HTTP. Restrict inbound access before starting. Keep the install, database, logs and backups readable only by authorized accounts. Never expose the service to the internet.

For this walkthrough you need one Cisco video endpoint you are authorized to monitor, its management IP, login and time zone. No Pexip, Zoom, MCP client, import files, Git or system Python is required. A configured service can contact devices immediately. Paused rooms are checked daily and can resume automatically.

## 2. Extract the package

Verify `DLSentinel-Windows.zip` against the checksum supplied by your trusted builder. Extract the whole archive to `C:\` so that `C:\DLSentinel-Windows\START_DLSENTINEL.bat` exists. Avoid a doubled folder name. If you received the email-safe variant, first restore the launcher names per `READ_ME_FIRST.txt`.

## 3. Generate credentials

Open **PowerShell** on the server. Run each line separately on a private console.

```powershell
Set-Location C:\DLSentinel-Windows
.\python_embed\python.exe -c "import secrets; print(secrets.token_hex(32))"
.\python_embed\python.exe -c "import secrets; print(secrets.token_hex(32))"
.\python_embed\python.exe tools\hash_password.py
```

- The first random value goes in `web.secret_key`. It signs browser sessions.
- The second goes in `web.api_token`. Treat it as an operator credential.
- Enter a new administrator password twice at the prompt. Paste the entire printed hash into `web.users[0].password_hash` in your editor. Keep the original password for sign-in. Never paste the hash into PowerShell, where dollar signs can be interpreted.

## 4. Configure one room

The default package already contains `sentinel_config.json` beside the launcher. It starts as a copy of `sentinel_config.example.json`. Leave the example intact. If your administrator provided a private build, review the supplied settings with them before making changes.

1. In the **default** package, replace the contents of `sentinel_config.json` with the [minimal JSON](configuration.md#a-minimal-working-config). Save as UTF-8 plain text with the exact file name, keeping the JSON quotes around strings.
2. Replace all `CHANGEME` values, including the device password. Enter the three web values from step 3. The browser username in this example is `operator`.
3. Replace the sample room name, school, IP and device username. The minimal example selects HTTPS because the default auto mode can fall back to plain HTTP. The codec client does not verify server certificates. Set the local IANA time zone and school hours. The example uses the default management port 443. See [device entries](configuration.md#device-entries) for connection settings.
4. Once this room is approved for polling, set its `monitor` to `true`. Keep `scheduling_enabled` set to `false`. Both are JSON booleans without quotes. The example uses codec dialing and omits optional integrations.

## 5. Check before starting

From the same PowerShell window, run both offline checks.

```powershell
.\python_embed\python.exe dl_sentinel.py --check-config
.\python_embed\python.exe -c "from sentinel.config import load_config, require_web_config; require_web_config(load_config().web); print('Web settings OK')"
```

Look for `Config file OK`, review the effective settings and warnings, then look for `Web settings OK`. The first check parses the file even with placeholder credentials. The second applies the web startup rules. Neither checks the device login or proves the browser password works. Keep the output private.

## 6. Start and verify

1. Double-click `START_DLSENTINEL.bat`. Leave the window open. On the server visit [http://localhost:8090](http://localhost:8090). The bare Python application defaults to port 8080.
2. Sign in with `operator` and the password you typed in step 3. Check the dashboard for your room. Allow a polling interval (60 seconds by default), then open the room to inspect its status. Check [service health](http://localhost:8090/healthz) separately. A healthy process can still have an unreachable device.
3. For an empty installation, start with the [operator guide](how_to_use.md). Add devices with unique names. Review SIP routing, call direction, scheduling and time zone before enabling automatic calls. No sample classes are loaded.
4. To stop, run `STOP_DLSENTINEL.bat` in the install directory and confirm it reports success. Start again after editing settings. Use a maintenance window on an active system.

## 7. Optional startup at boot

After a successful foreground test, stop the foreground process. For the standard install path, review and run `tools\INSTALL_BOOT_TASK.bat` as administrator. It registers the **DL Sentinel** task as SYSTEM. Protect the folder from untrusted writes. Use the supplied launchers to control that task and avoid duplicate startup tasks. See [starting on boot](runbook.md#starting-on-boot) and [optional watchdog](runbook.md#9-the-watchdog).

## Troubleshooting

| Symptom | Check |
|---|---|
| Missing launcher or embedded Python | Confirm you extracted the portable ZIP in full. A source download has no embedded runtime. |
| Unknown setting or JSON error | Read the first error, check commas, quotes and the file extension, then repeat both checks. |
| Web credentials rejected | Replace every web placeholder. The API token must be at least 32 characters. Regenerate the password hash if needed. |
| No page or wrong build | Read `sentinel_log.txt` in the install folder and check whether another process owns port 8090. |
| Local access works but remote access fails | Review routing and firewall rules for approved clients on the management network. |
| Room is paused or down | Verify monitoring, address, port, credentials and reachability from the server. See [room troubleshooting](runbook.md#why-is-it-down-read-the-error-line-before-you-drive-anywhere). |
| No classes appear | A new database starts empty. See [scheduling classes](how_to_use.md#4-scheduling-classes). |

For backups, recovery and upgrades see the [runbook](runbook.md).
