"""Strictly read-only Crestron CTP console probes.

Connects to TCP 41795 and sends only the fixed ``PROBE_COMMANDS`` allowlist.
Never authenticates: it stops when the startup prompt asks for credentials or
redirects to the secure port, and never answers later auth text. Results are
plain dictionaries.
"""

import contextlib
import re
import socket

CTP_PORT = 41795
LIVENESS_PORT = 443
CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 2.5

# Only documented, non-mutating console queries.
PROBE_COMMANDS = ("ver", "progcomments", "dumpdmipconfig")
AUTH_MARKERS = ("login", "username", "password", "logon")

# A secure-CTP controller answers every plaintext command with this redirect;
# it is configuration state, not a broken controller.
SECURE_REDIRECT_MARKER = "redirect:connect to secure port"


def _recv_available(sock, timeout):
    """Drain currently available console bytes without waiting indefinitely."""
    sock.settimeout(timeout)
    chunks = []
    try:
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
            sock.settimeout(0.4)
    except socket.timeout:
        pass
    return b"".join(chunks)


def check_liveness(ip, port=LIVENESS_PORT):
    """Classify whether another known TCP port proves that the host is up."""
    try:
        connection = socket.create_connection(
            (ip, port), timeout=CONNECT_TIMEOUT)
        connection.close()
        return "open"
    except ConnectionRefusedError:
        return "refused"
    except (socket.timeout, TimeoutError):
        return "timeout"
    except OSError as exc:
        return f"error:{exc}"


def _secure_port(text):
    """Return the redirected secure CTP port, or None for ordinary output."""
    if SECURE_REDIRECT_MARKER not in (text or "").lower():
        return None
    match = re.search(r"secure port\s*(\d+)", text, re.I)
    return match.group(1) if match else "unknown"


def probe_one(ip):
    """Probe one controller with the fixed read-only command sequence."""
    result = {
        "ip": ip,
        "status": None,
        "banner": "",
        "auth_required": False,
        "commands": {},
        "ctp_fail_reason": None,
        "secure_port": None,
    }
    result["liveness_443"] = check_liveness(ip)
    try:
        connection = socket.create_connection(
            (ip, CTP_PORT), timeout=CONNECT_TIMEOUT)
    except ConnectionRefusedError:
        result["status"] = "unreachable"
        result["ctp_fail_reason"] = "refused"
        return result
    except (socket.timeout, TimeoutError):
        result["status"] = "unreachable"
        result["ctp_fail_reason"] = "timeout"
        return result
    except Exception as exc:
        result["status"] = "unreachable"
        result["ctp_fail_reason"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    try:
        banner = _recv_available(connection, READ_TIMEOUT)
        result["banner"] = banner.decode("utf-8", errors="replace").strip()
        if any(marker in result["banner"].lower()
               for marker in AUTH_MARKERS):
            result["status"] = "auth_required"
            result["auth_required"] = True
            return result

        # Some consoles do not show a prompt until the client sends a newline.
        connection.sendall(b"\r\n")
        nudge = _recv_available(connection, READ_TIMEOUT)
        nudge_text = nudge.decode("utf-8", errors="replace")
        if any(marker in nudge_text.lower() for marker in AUTH_MARKERS):
            result["status"] = "auth_required"
            result["auth_required"] = True
            return result
        secure_port = _secure_port(nudge_text)
        if secure_port:
            result["status"] = "secure_ctp_required"
            result["secure_port"] = secure_port
            return result

        for command in PROBE_COMMANDS:
            connection.sendall(command.encode("ascii") + b"\r\n")
            response = _recv_available(connection, READ_TIMEOUT)
            text = response.decode("utf-8", errors="replace").strip()
            result["commands"][command] = text
            secure_port = _secure_port(text)
            if secure_port:
                result["status"] = "secure_ctp_required"
                result["secure_port"] = secure_port
                return result
            if any(marker in text.lower() for marker in AUTH_MARKERS):
                result["auth_required"] = True

        result["status"] = "probed"
    except Exception as exc:
        result["status"] = result["status"] or "error_mid_probe"
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        with contextlib.suppress(Exception):
            connection.close()
    return result


def probe_controllers(controllers, progress_fn=None):
    """Probe controller records and return results with inventory identity.
    ``progress_fn(index, total, controller, result)`` runs after each probe.
    """
    results = []
    total = len(controllers)
    for index, controller in enumerate(controllers, 1):
        result = probe_one(controller["ip"])
        result.update({
            "asset_id": controller["asset_id"],
            "school": controller["school"],
            "room": controller["room"],
            "model": controller["model"],
        })
        results.append(result)
        if progress_fn:
            progress_fn(index, total, controller, result)
    return results


def host_alive(result):
    """Whether CTP or the independent liveness port proves the host is up."""
    if result["status"] in ("probed", "auth_required"):
        return True
    return result.get("liveness_443") in ("open", "refused")
