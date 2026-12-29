<p align="center">
  <img src="docs/images/hero.png" alt="DL Sentinel: the dashboard showing ten video rooms, three in a call, one warning and one down" width="900">
</p>

<p align="center">
  <b>Watch distance-learning rooms, schedule classes and run calls from a browser.</b><br>
  Works with Cisco codecs, Pexip conferences and optional Zoom integrations.
</p>

<p align="center">
  <a href="https://github.com/ianpetersGH/dl-sentinel/actions/workflows/ci.yml"><img src="https://github.com/ianpetersGH/dl-sentinel/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%20%7C%203.12-3776ab" alt="Python 3.11 or 3.12">
  <img src="https://img.shields.io/badge/runs%20on-Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-30363d" alt="Runs on Windows, macOS and Linux">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3fb950" alt="MIT license"></a>
</p>

<p align="center">
  <a href="#a-look-around">A look around</a> ·
  <a href="#try-the-demo-in-two-minutes">Try the demo</a> ·
  <a href="#use-it-for-real">Use it for real</a> ·
  <a href="docs/README.md">Docs</a>
</p>

---

## What it is

Schools share teachers over video: one teacher, several classrooms, often in different districts. Someone has to make sure every room is working, connect the right rooms at the bell and know what went wrong when a class did not happen.

DL Sentinel is the control desk for that job.

- **Watch.** It checks every video room and shows which are up, in a call, warning or down. Alerts say what needs a person.
- **Schedule and connect.** Enter the term's classes once. At the bell it dials the rooms, checks that each one joined and tears the call down at the end.
- **Fix it live.** The Class Board shows every class on air, room by room, with buttons to re-dial, pull a room in or end the class.
- **Review.** Reports give delivery, reliability, connect time, uptime and usage for any date range.

It is one Python service with a SQLite database and a web page. No cloud account is needed to run it.

## A look around

Every picture below comes from the built-in demo. The rooms, schools and classes are invented.

<table>
<tr>
<td width="50%" valign="top">
<a href="docs/images/dashboard.png"><img src="docs/images/dashboard.png" alt="Dashboard: alert cards above a list of ten rooms coloured by status"></a>
<b>Dashboard.</b> Every room at a glance. Alerts on top, live calls below.
</td>
<td width="50%" valign="top">
<a href="docs/images/class-board.png"><img src="docs/images/class-board.png" alt="Class Board: two classes on air and two starting next period, with each room's call state and action buttons"></a>
<b>Class Board.</b> What is on air this minute and what starts next, with the buttons to fix it.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="docs/images/schedule.png"><img src="docs/images/schedule.png" alt="Schedule: a week calendar of classes coloured completed, on air, degraded, failed, scheduled and paused"></a>
<b>Schedule.</b> The week's classes, coloured by how each went. Recurring classes, one-offs, holidays and delays.
</td>
<td width="50%" valign="top">
<a href="docs/images/reports.png"><img src="docs/images/reports.png" alt="Reports: class delivery totals and a reliability table per class"></a>
<b>Reports.</b> Class delivery, reliability by class and by room, time to connect, uptime and usage. Export to CSV.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="docs/images/configs.png"><img src="docs/images/configs.png" alt="Configs: each room's saved codec settings and whether they match the baseline"></a>
<b>Configs.</b> A nightly backup of every codec's settings, and what has drifted from the baseline.
</td>
<td width="50%" valign="top">
<a href="docs/images/tutoring.png"><img src="docs/images/tutoring.png" alt="Tutoring: a week of Zoom tutoring sessions marked completed, late start or not started"></a>
<b>Tutoring.</b> Zoom tutoring sessions: did each one start on time, and did anyone join.
</td>
</tr>
</table>

## Try the demo in two minutes

The demo runs on your computer only. It opens on an invented school day already in progress: ten rooms, classes on air, a room that is down and five weeks of history. Nothing is dialed and no device is contacted.

You need Python 3.11 or 3.12, a browser and internet access to install the dependencies. No hardware, accounts or configuration.

**macOS or Linux**

```sh
git clone https://github.com/ianpetersGH/dl-sentinel.git
cd dl-sentinel
./demo.sh
```

**Windows PowerShell**

```powershell
git clone https://github.com/ianpetersGH/dl-sentinel.git
cd dl-sentinel
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements.lock
.\.venv\Scripts\python.exe tools\sandbox_server.py --port 8088 --auto-login
```

No Git? Download the source ZIP from the green **Code** button, extract it and start from the folder that holds `requirements.lock`. If you have Python 3.11, use `py -3.11`.

Then open [http://127.0.0.1:8088](http://127.0.0.1:8088) on the same computer. You are signed in already.

### What to look at

1. **Dashboard.** Ten fictional rooms: three in a call, one with a warning, one down and one paused. Click a row for its history.
2. **Class Board.** The two classes on air and the next ones due.
3. **Schedule** and **Reports.** Today's timetable and five weeks of made-up history. The day is laid out around your clock each time the demo starts.
4. **[Configs](http://127.0.0.1:8088/configs).** Select **Applegate DL Room**. Its saved settings have drifted from the baseline.
5. **Tutoring.** Open the **tutoring demo** address printed in the terminal. It shows last week, with sample sessions and simulated Zoom results.

Press **Ctrl+C** in the terminal to stop. Each run starts with fresh data in a new temporary folder. Use only synthetic data in the demo.

<details>
<summary><b>More about the demo</b></summary>

- If the port is busy, run `./demo.sh 8089` (or change `8088` to `8089` on Windows) and use the new address.
- To sign in by hand, leave out `--auto-login`. Sign in as `sandbox` with the printed `password` value, without its quotes. The separate `bearer_token` is for API clients.
- If Python cannot find Flask or Werkzeug, repeat the install line with the same interpreter used to start the demo. A missing `requirements.lock` usually means you are one folder above or below the source root.
- The sandbox binds to loopback, leaves the service threads stopped and refuses every outbound connection. A button that would reach a room or a bridge, such as **End class**, **Re-dial** or **Connect Now**, answers with a sandbox error.
- The [two-room example](examples/README.md) is a separate set of files for learning the import formats.
- Downloaded `DLSentinel-Windows.zip`? That is the portable service for a real installation, and it has no demo. Follow the [Windows first-run guide](docs/one_pager.md) before starting it.

</details>

## Use it for real

> [!WARNING]
> A configured installation can contact devices and start calls. The service uses plain HTTP and is meant for an isolated management network. Never expose it to the internet. Read [Security](SECURITY.md) first.

The real service is `dl_sentinel.py` with your own config. The usual home for it is a Windows machine on the management network, running the portable package, which carries its own Python.

1. **Learn the files.** The [example walkthrough](examples/README.md) connects two fictional studios to a paused astronomy class and shows the matching codec snapshots, closures, tutoring schedule and optional integration settings.
2. **Build the package.** From this source, `tools/package_windows.py` makes `DLSentinel-Windows.zip`. See [Windows deployment](docs/windows_deployment_guide.md).
3. **Install it.** Follow [first installation on Windows](docs/one_pager.md): credentials, one room, a check, then start.
4. **Run the day.** The [operator guide](docs/how_to_use.md) covers every page. The [runbook](docs/runbook.md) covers triage, recovery and upgrades.

| To do this | Start here |
|---|---|
| Set up credentials and rooms | [Example configuration](sentinel_config.example.json) · [Settings](docs/configuration.md) |
| Install or upgrade | [Windows package](docs/windows_deployment_guide.md) · [First run](docs/one_pager.md) |
| Manage calls and schedules | [Operator guide](docs/how_to_use.md) · [Runbook](docs/runbook.md) |
| Integrate another tool | [HTTP API](docs/api.md) · [MCP adapter](docs/agent_mcp.md) |
| Develop or run tests | [Contributing](CONTRIBUTING.md) · [Architecture](docs/developer_guide.md) |
| Review access and network requirements | [Security](SECURITY.md) · [Documentation map](docs/README.md) |

**Keep live data private.** Real configurations, schedules, snapshots and databases belong in restricted local storage, never in a public repository. Running `dl_sentinel.py` starts the real application with a valid config. A source ZIP has no Git checkout guard.

## How it fits together

```mermaid
flowchart LR
    P["Operators<br><i>any browser</i>"] --> S
    T["Other tools<br><i>HTTP API, MCP adapter</i>"] --> S
    subgraph S["DL Sentinel"]
        direction TB
        W["Web pages"] --- C["Poller, scheduler<br>and call control"] --- D[("SQLite<br>history")]
    end
    S -- "status, dial, hang up" --> R["Cisco codecs<br><i>the classrooms</i>"]
    S -- "rooms to meet in, dial-out" --> X["Pexip<br><i>conferences</i>"]
    S -. "optional" .-> Z["Zoom<br><i>meetings and attendance</i>"]
```

- The **poller** asks each codec how it is doing and records the answer. That history feeds the dashboard, the alerts and the reports.
- The **scheduler** turns the timetable into calls at the bell, then checks that every room really joined.
- Everything is kept in one SQLite file, with backups. See the [architecture notes](docs/developer_guide.md).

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
