# Windows deployment

## Pick your starting point

- **Have a portable ZIP?** Follow [first installation on Windows](one_pager.md). The package includes its own runtime.
- **Want a demo?** The source README covers the loopback sandbox. A demo needs no package.
- **Building from a clone or source ZIP?** Use the instructions below from the source directory with `tools/package_windows.py` and `requirements.lock`. These build tools are excluded from the portable download.

## Build a portable package

Start with the virtual environment from the source README, including the runtime dependencies. Either Python 3.11 or 3.12 can build the package. The builder downloads and verifies a pinned **Windows x64 Python 3.11** runtime and Windows wheels. Building requires internet access. A source ZIP without Git produces a build stamp without a commit ID.

**PowerShell**

```powershell
.\.venv\Scripts\python.exe tools\package_windows.py
Get-FileHash .\dist\DLSentinel-Windows.zip -Algorithm SHA256
Get-Content .\dist\SHA256SUMS.txt
```

**macOS or Linux**

```sh
.venv/bin/python tools/package_windows.py
(cd dist && shasum -a 256 -c SHA256SUMS.txt)
```

Compare the PowerShell hash against the matching filename. On Linux with GNU coreutils you can use `sha256sum -c SHA256SUMS.txt` inside `dist/`. A matching checksum checks the bytes against that list. Obtain the list from a trusted source.

| Output under `dist/` | Purpose |
|---|---|
| `DLSentinel-Windows.zip` | Standard portable installation. Extract it on the Windows host. |
| `DLSentinel-Windows-emailsafe.zip` | Same data with launcher extensions changed. Read `READ_ME_FIRST.txt` after extraction. |
| `DLSentinel-Windows.manifest.json` | Standard ZIP identity for the upgrade client. |
| `SHA256SUMS.txt` | Checksums for the distribution files. |
| `DLSentinel-Windows/` | Temporary build tree. The next build replaces it. Never use it as an installation. |

Both default ZIPs contain example settings as `sentinel_config.json` and `sentinel_config.example.json`. The builder excludes any active source-root configuration, schedule and codec baselines. Follow the [one-room walkthrough](one_pager.md#4-configure-one-room) before launching. Test the installation, login, health, backup and restore in isolation.

## Optional private site build

Use a separate, restricted build directory. To supply your own site settings, append `--site-dir` and the absolute path of a private directory to the build command. For example, in PowerShell:

```powershell
.\.venv\Scripts\python.exe tools\package_windows.py --site-dir "D:\Private\SentinelSite"
```

The directory must contain `sentinel_config.json`. It may contain `codec_configs/` and `schedule/`. Review those folders in full before building. Both ZIPs and the extracted build tree can now include credentials and private data. Keep the entire output private. The email-safe variant provides no redaction or encryption.

## Upgrades

Extract the new package away from the existing installation. Read `UPDATE_GUIDE.txt` and [runbook §15](runbook.md#15-upgrading-to-a-new-package). Back up the installation and database before replacing code. The default package is for code updates only. A difference between your settings and the example is expected. Preserve your private settings and leave the example schedule and credentials out of the running installation.

The upgrader preserves the active configuration and database. A private package with `schedule/` or `codec_configs/` replaces the corresponding folders on disk. The schedule in the database changes only through a separate scheduling operation. See [runbook §17](runbook.md#17-pushing-a-schedule-change) for that workflow.
