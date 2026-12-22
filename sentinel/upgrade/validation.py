"""Bounded candidate-config validation, outside the running service process.

This is a process boundary for authenticated deployment code, not a hostile
code sandbox. The child still has the service account's filesystem rights.
It receives synthetic secret values and an environment without credentials.
"""

import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

MAX_OUTPUT = 128 * 1024
TIMEOUT_SEC = 120
SECRET_WORDS = ("password", "secret", "token", "hash", "key")
# A field named just `key` is an identifier (connection_types[].key), not a
# secret: masked, equal-length keys collided and read as duplicates.
IDENTIFIER_FIELDS = frozenset({"key"})


def validation_config(value, key="", _replacements=None):
    """Retain schema/type/length and valid token equality, withholding secrets."""
    if _replacements is None:
        _replacements = {}
    if isinstance(value, dict):
        return {k: validation_config(v, k, _replacements) for k, v in value.items()}
    if isinstance(value, list):
        return [validation_config(v, key, _replacements) for v in value]
    if (isinstance(value, str) and value
            and key.lower() not in IDENTIFIER_FIELDS
            and any(word in key.lower() for word in SECRET_WORDS)):
        if "hash" in key.lower() and "$" in value:
            # Keep algorithm/iteration metadata and separators so malformed
            # hashes remain malformed. Salt/digest contents are not needed.
            pieces = value.split("$")
            return "$".join([pieces[0], *("a" * len(p) for p in pieces[1:])])
        stripped = value.strip()
        if not stripped:
            return value
        leading, trailing = len(value) - len(value.lstrip()), len(value) - len(value.rstrip())
        if stripped not in _replacements:
            # Valid API/deploy credentials are at least 32 characters. Keep
            # their equality/inequality constraints without deriving output
            # from secret material. Short values keep their invalid length.
            replacement = "x" * len(stripped)
            if len(stripped) >= 32:
                for _ in range(32):
                    replacement = secrets.token_hex((len(stripped) + 1) // 2)[:len(stripped)]
                    if replacement not in _replacements.values():
                        break
                else:
                    raise ValueError("could not generate distinct synthetic credentials")
            _replacements[stripped] = replacement
        return value[:leading] + _replacements[stripped] + (value[-trailing:] if trailing else "")
    return value


def environment(directory):
    result = {key: os.environ[key] for key in ("SystemRoot", "WINDIR")
              if key in os.environ}
    result.update(TEMP=str(directory), TMP=str(directory),
                  PATH=str(Path(sys.executable).parent))
    if sys.platform.startswith("linux"):
        # Relocatable setup-python installs need their own libpython. Derive
        # that one trusted directory, never copy an ambient loader search path.
        result["LD_LIBRARY_PATH"] = str(Path(sys.base_prefix) / "lib")
    return result


def _gated_python_args(args):
    """Hold our installed-Python -c entry point until its Windows job exists."""
    gated = list(args)
    try:
        index = gated.index("-c") + 1
        code = gated[index]
    except (ValueError, IndexError):
        raise ValueError("candidate validation requires a Python -c entry point") from None
    gated[index] = (
        "import sys\n"
        "if sys.stdin.buffer.read(1) != b'\\x01':\n"
        "    raise SystemExit('validation job gate was not released')\n"
        "sys.stdin.close()\n"
        f"exec(compile({code!r}, '<string>', 'exec'))\n")
    return gated


def bounded_run(args, *, cwd, env, timeout=TIMEOUT_SEC):
    """Run installed Python, bounded by output, lifetime and a Windows job."""
    windows = os.name == "nt"
    command = _gated_python_args(args) if windows else args
    process = subprocess.Popen(command, stdin=subprocess.PIPE if windows else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               cwd=cwd, env=env,
                               start_new_session=not windows,
                               creationflags=0x08000000 if windows else 0)
    job = None
    if windows:
        from .validation_job import Job
        try:
            job = Job(process)
            # Only the trusted Python gate can run before assignment. The
            # candidate cannot finish (or fork) while Job attaches its limits.
            with process.stdin:
                process.stdin.write(b"\x01")
                process.stdin.flush()
        except BaseException:
            with suppress(OSError):
                process.stdin.close()
            if job is not None:
                job.close()
            process.kill()
            process.wait(timeout=5)
            process.stdout.close()
            raise

    def terminate():
        if job is not None:
            job.close()
        else:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

    output = bytearray()
    overflow = threading.Event()

    def consume():
        try:
            while chunk := process.stdout.read(4096):
                if len(output) + len(chunk) > MAX_OUTPUT:
                    overflow.set()
                    break
                output.extend(chunk)
        finally:
            process.stdout.close()

    reader = threading.Thread(target=consume, daemon=True)
    reader.start()
    try:
        # The reader reports overflow; wait in short bounded slices so it
        # never needs to race the main thread closing the Windows job.
        deadline = time.monotonic() + timeout
        while process.poll() is None and not overflow.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=min(0.05, remaining))
    finally:
        terminate()
        process.wait(timeout=5)
        reader.join(5)
    if reader.is_alive():
        raise subprocess.SubprocessError("candidate validator retained its output pipe")
    if overflow.is_set():
        raise subprocess.SubprocessError("candidate validator exceeded output limit")
    return subprocess.CompletedProcess(args, process.returncode,
                                       output.decode("utf-8", "replace"), "")


def run(package_dir, config_path, runner=None):
    package_dir = Path(package_dir).resolve()
    config = validation_config(json.loads(Path(config_path).read_text("utf-8")))
    with tempfile.TemporaryDirectory(prefix=".validate-", dir=Path(config_path).parent) as temp:
        directory = Path(temp)
        safe_config = directory / "config.json"
        safe_config.write_text(json.dumps(config), "utf-8")
        # Run only the --check-config entry point with the installed Python.
        # -I ignores user site/PYTHONPATH, -B prevents candidate-tree changes,
        # and -X utf8 makes pipe decoding independent of the Windows code page.
        bootstrap = ("import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
                     "sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')")
        args = [sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap,
                str(package_dir), str(package_dir / "dl_sentinel.py"),
                "--check-config", "--config", str(safe_config)]
        return (runner or bounded_run)(args, cwd=str(directory),
                                       env=environment(directory), timeout=TIMEOUT_SEC)
