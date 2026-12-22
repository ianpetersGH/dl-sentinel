"""Nonsecret call origin, persisted to avoid rebinding local IDs on restart."""

import json
import ipaddress
import hashlib
from contextlib import suppress
from urllib.parse import urlsplit


def device_origin(device):
    address = device.ip.strip().lower().rstrip('.')
    with suppress(ValueError):
        address = str(ipaddress.ip_address(address.strip('[]')))
    return {"ip": address, "port": device.port,
            "type": device.type,
            "sip_identity_sha256": hashlib.sha256((device.sip_uri or "").strip().encode()).hexdigest()}


def node_origin(config):
    if config is None:
        return None
    parsed = urlsplit(config.address)
    # Never persist embedded credentials, query tokens, or fragments.
    return {"scheme": parsed.scheme.lower(), "host": (parsed.hostname or "").lower(),
            "port": parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
            "path": parsed.path.rstrip("/")}


def capture_origin(config, devices):
    return {"version": 1, "pexip": node_origin(config.pexip),
            "rooms": {dev.name: device_origin(dev) for dev in devices}}


def parse_origin(value):
    try:
        result = json.loads(value) if isinstance(value, str) else value
        if not isinstance(result, dict) or result.get("version") != 1:
            return None
        if not isinstance(result.get("rooms"), dict) or "pexip" not in result:
            return None
        return result
    except (TypeError, ValueError):
        return None


def endpoint(origin):
    if not isinstance(origin, dict) or not origin.get("ip") or not origin.get("port"):
        return None
    return origin.get("ip"), origin.get("port"), origin.get("type")
