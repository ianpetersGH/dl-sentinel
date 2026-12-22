"""The updater's operating-system actions, on Windows.

Kept apart from the updater so tests drive the whole flow with a fake.
Every command is a fixed argument list (no shell), with a timeout.
"""

import json
import re
import shutil
import socket
import subprocess
import time
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

CREATE_NO_WINDOW = 0x08000000


def _run(args, timeout=60, encoding=None):
    kwargs = {"capture_output": True, "text": True, "timeout": timeout}
    if encoding:
        kwargs.update(encoding=encoding, errors="replace")
    if hasattr(subprocess, "STARTUPINFO"):
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(args, **kwargs)


class WindowsSystem:
    def now(self):
        return datetime.now()

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    def task_exists(self, name):
        return _run(["schtasks", "/query", "/tn", name]).returncode == 0

    def task_state(self, name):
        """Numeric Task Scheduler state, or None if it cannot be established.

        COM avoids the localized text returned by schtasks. Only Disabled
        (1) and Ready (3) prove inactivity; Queued (2), Running (4) and
        Unknown (0) must not permit clearing a journal.
        """
        quoted = name.replace("'", "''")
        result = _run(["powershell", "-NoProfile", "-Command",
                       "$ErrorActionPreference='Stop'; "
                       "$s=New-Object -ComObject Schedule.Service; $s.Connect(); "
                       f"[int]$s.GetFolder('\\').GetTask('{quoted}').State"])
        try:
            state = int(result.stdout.strip())
        except ValueError:
            return None
        return state if result.returncode == 0 and state in range(5) else None

    def end_task(self, name):
        _run(["schtasks", "/end", "/tn", name])

    def run_task(self, name):
        result = _run(["schtasks", "/run", "/tn", name])
        if result.returncode != 0:
            raise RuntimeError(f"schtasks /run {name}: "
                               f"{(result.stdout + result.stderr).strip()}")

    def listener_pid(self, port):
        out = _run(["netstat", "-ano", "-p", "tcp"]).stdout
        for line in out.splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[0].upper() == "TCP"
                    and parts[1].endswith(f":{port}")
                    and parts[3].upper() == "LISTENING"):
                return int(parts[4])
        return None

    def process_image(self, pid):
        from .windows_process import image_path
        return image_path(pid)

    def process_details(self, pid):
        result = _run(["powershell", "-NoProfile", "-Command",
                       "[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
                       f"Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' | "
                       "Select-Object ExecutablePath,CommandLine,CreationDate | ConvertTo-Json -Compress"],
                      encoding="utf-8")
        value = _json(result.stdout) if result.returncode == 0 else None
        return value if isinstance(value, dict) else None

    def kill(self, pid):
        _run(["taskkill", "/F", "/PID", str(int(pid))])

    def port_free(self, port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            try:
                return probe.connect_ex(("127.0.0.1", port)) != 0
            except OSError:
                return True

    def disk_free(self, path):
        return shutil.disk_usage(str(path)).free

    def check_config(self, install, config_path):
        python = install / "python_embed" / "python.exe"
        result = _run([str(python), "-X", "utf8", str(install / "dl_sentinel.py"),
                       "--check-config", "--config", str(config_path)],
                      timeout=120, encoding="utf-8")
        return result.returncode == 0, result.stdout + result.stderr

    def healthz(self, port):
        request = Request(f"http://127.0.0.1:{port}/healthz",
                          headers={"Accept": "application/json"})
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, _json(response.read())
        except HTTPError as e:
            return e.code, _json(e.read())
        except (URLError, OSError):
            return None, None


def _json(raw):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


_SAFE_ARG = re.compile(r'^[^"%^&|<>]*$')


def cmd_quote(value):
    """A value for a `set "NAME=value"` line in a .cmd file; refuses the
    characters cmd would expand or split on."""
    value = str(value)
    if not _SAFE_ARG.match(value):
        raise ValueError(f"unsafe path for a cmd file: {value!r}")
    return value
