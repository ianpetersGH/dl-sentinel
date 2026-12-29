# DL Sentinel

DL Sentinel monitors distance-learning rooms, schedules classes and manages calls from a browser. It supports Cisco codecs, Pexip conferences and optional Zoom integrations. The dashboard shows room status, the class board tracks active calls, and the schedule editor handles recurring classes and closures.

## Try 2.17.3 locally

**Downloaded the source ZIP or cloned the repository?** Extract the ZIP if needed. Open a terminal in the folder containing `requirements.lock` and `tools/`. The demo needs Python 3.11 or 3.12, a browser and internet access to install dependencies. You can skip Git, Node.js, hardware, accounts and site configuration.

**Downloaded `DLSentinel-Windows.zip`?** That's the portable service for a real installation. Follow the [Windows first-run guide](docs/one_pager.md) before starting it. The demo is in the source download only.

### macOS or Linux

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.lock
.venv/bin/python tools/sandbox_server.py --port 8088
```

### Windows PowerShell

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements.lock
.\.venv\Scripts\python.exe tools\sandbox_server.py --port 8088
```

If you have Python 3.11, use `python3.11` or `py -3.11` on the first line. The commands use the virtual environment directly, so you can leave your shell settings alone.

### Your first sign-in

1. Keep the terminal open. Wait for **DL Sentinel SANDBOX** and open [http://127.0.0.1:8088](http://127.0.0.1:8088) on the same computer. Sign in as `sandbox` with the printed `password` value, without its quotes. The separate `bearer_token` is for API clients.
2. Look around an invented school day, already in progress. The Dashboard shows ten fictional rooms: three in a call, one with a warning, one down and one paused. The Class Board shows the two classes on air and the next ones due. Schedule and Reports hold today's timetable and five weeks of made-up history. The day is laid out around your clock each time the demo starts.
3. Open [Configs](http://127.0.0.1:8088/configs) and select **Applegate DL Room**. Its saved settings have drifted from the baseline.
4. Open the **tutoring demo** URL printed in the terminal. It selects last week, including sample Math sessions and simulated Zoom results. The [two-room example](examples/README.md) is a separate set of files for learning the import formats.
5. Press **Ctrl+C** in the terminal to stop. Run just the last command again for a new database and password. Each run uses a separate temporary folder whose path appears at startup. Use only synthetic data.

If the port is busy, change `8088` to `8089` and follow the new terminal URLs. If Python cannot find Flask or Werkzeug, repeat the install line with the same interpreter used to start the demo. A missing `requirements.lock` usually means you are one folder above or below the source root.

The sandbox binds to loopback, leaves the service threads stopped and refuses every outbound connection. A button that would reach a room or a bridge, such as **End class**, **Re-dial** or **Connect Now**, answers with a sandbox error. Use it for UI exploration. Running `dl_sentinel.py` starts the real application with a valid config. A source ZIP has no Git checkout guard.

## Adapt it to your network

Start with the [example walkthrough](examples/README.md). It connects two fictional studios to a paused astronomy class and shows the corresponding codec snapshots, closures, tutoring schedule and optional integration settings.

| To do this | Start here |
|---|---|
| Set up credentials and rooms | [Example configuration](sentinel_config.example.json) · [Settings](docs/configuration.md) |
| Install or upgrade | [Windows package](docs/windows_deployment_guide.md) · [First run](docs/one_pager.md) |
| Manage calls and schedules | [Operator guide](docs/how_to_use.md) · [Runbook](docs/runbook.md) |
| Integrate another tool | [HTTP API](docs/api.md) · [MCP adapter](docs/agent_mcp.md) |
| Develop or run tests | [Contributing](CONTRIBUTING.md) · [Architecture](docs/developer_guide.md) |
| Review access and network requirements | [Security](SECURITY.md) · [Documentation map](docs/README.md) |

**Keep live data private.** Real configurations, schedules, snapshots and databases belong in restricted local storage. The service uses plain HTTP and is intended for an isolated management network. Starting a configured installation can contact devices and initiate calls. Use the sandbox for exploration.

## Verify the examples

After the demo install, run the five offline example checks from the source root. They exercise the sample schedule, device snapshots, tutoring import and startup safeguards.

**macOS or Linux**

```sh
.venv/bin/python -m unittest discover -s tests -p test_public_examples.py
```

**Windows PowerShell**

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_public_examples.py
```

Expect `Ran 5 tests` and `OK`. For the full suite, see [Contributing](CONTRIBUTING.md#running-the-tests).

## Release notes

In 2.17.3, health requests no longer read backup databases. Maintenance remembers check results across restarts and defers expensive work during startup. Check the backup verification flag before treating a reported backup as verified. See the [release checks](release_checks.md).

## License

MIT. See [LICENSE](LICENSE).
