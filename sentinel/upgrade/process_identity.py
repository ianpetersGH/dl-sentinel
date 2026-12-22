"""Conservative identity checks for the operator's STOP launcher."""

import ntpath
import shlex
from pathlib import Path


def owns_listener(details, install):
    if not isinstance(details, dict) or not details.get("CreationDate"):
        return False
    expected = str(Path(install).resolve() / "python_embed" / "python.exe")
    image = details.get("ExecutablePath")
    if not isinstance(image, str) or ntpath.normcase(image) != ntpath.normcase(expected):
        return False
    command = details.get("CommandLine")
    if not isinstance(command, str):
        return False
    try:
        # The shipped launchers use simple quoted paths, never escaped
        # quote characters. Unsupported command forms fail closed.
        args = [value.removeprefix('"').removesuffix('"')
                for value in shlex.split(command, posix=False)]
    except ValueError:
        return False
    if not args:
        return False
    executable = ntpath.normcase(args.pop(0))
    if executable not in (ntpath.normcase(expected), r".\python_embed\python.exe",
                          r"python_embed\python.exe"):
        return False
    while args and args[0] in ("-u", "-B", "-I", "-E", "-s", "-X"):
        if args.pop(0) == "-X" and (not args or args.pop(0) != "utf8"):
            return False
    if not args:
        return False
    script = args.pop(0)
    absolute = str(Path(install).resolve() / "dl_sentinel.py")
    if ntpath.normcase(script) == ntpath.normcase(absolute):
        return True
    # Existing generated boot wrappers are preserved through an upgrade.
    # Accept only their exact relative entry point and service arguments,
    # paired with the installed embedded interpreter's verified image.
    return (script == "dl_sentinel.py" and len(args) == 4
            and args[:3] == ["--host", "0.0.0.0", "--port"]
            and args[3].isascii() and args[3].isdigit())


def stop_listener(install, port, system):
    pid = system.listener_pid(port)
    if pid is None:
        return "DL Sentinel was not running on this port."
    identity = system.process_details(pid)
    if not owns_listener(identity, install):
        raise RuntimeError("Listener identity is not this DL Sentinel install; nothing was stopped.")
    # Recheck immediately before terminating, including the creation time,
    # so an observed PID replacement is never treated as the original child.
    if system.listener_pid(port) != pid or system.process_details(pid) != identity:
        raise RuntimeError("Listener changed during identity checks; nothing was stopped.")
    system.kill(pid)
    deadline = system.monotonic() + 30
    while not system.port_free(port):
        if system.monotonic() >= deadline:
            raise RuntimeError("The port is still occupied after stopping DL Sentinel.")
        system.sleep(0.25)
    return "DL Sentinel has stopped."
