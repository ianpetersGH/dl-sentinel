"""CodecClient — talk to TC / CE codecs over /getxml (status) and
/putxml (commands: Dial, Call Disconnect)."""

import base64
import socket
import ssl
import time
import xml.etree.ElementTree as ET
from urllib.error import HTTPError, URLError

from .config import DeviceConfig
from .constants import CONNECT_TIMEOUT_SEC, USER_AGENT
from .destinations import mask_zoom_host_key
from .http import call

READ_TIMEOUT_SEC = 5


class CodecCommandError(Exception):
    """A /putxml command reached the codec but was rejected (status=Error)."""


class CodecTransportError(Exception):
    """No protocol candidate reached the codec; carries every attempt's
    error, so an https failure is not buried by the http fallback."""


def _xml_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


class CodecClient:
    """Status reads and commands for TC and CE codecs. Parsing searches by
    tag name rather than fixed paths, so both layouts work."""

    def __init__(self):
        # protocol cache: device ip -> "https" | "http"
        self._protocol_cache = {}

    def invalidate_protocol_cache(self):
        """Drop this generation's protocol choices without old writes leaking in."""
        self._protocol_cache = {}

    def _build_url(self, ip, port, protocol, path):
        scheme = "https" if protocol == "https" else "http"
        return f"{scheme}://{ip}:{port}{path}"

    def _request_once(self, ip, port, protocol, username, password, path, data=None):
        url = self._build_url(ip, port, protocol, path)
        auth = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        headers = {"User-Agent": USER_AGENT, "Authorization": f"Basic {auth}"}
        if data is not None:
            headers["Content-Type"] = "text/xml"
        _status, _headers, body = call(
            "GET" if data is None else "POST", url, headers=headers, data=data,
            timeout=READ_TIMEOUT_SEC, verify=False)
        return body

    def _request(self, device: DeviceConfig, path, data=None):
        """Returns (response_bytes, protocol_used, latency_ms) or raises.

        Tries device.protocol if forced, else the cached protocol for this
        ip, else https then http. Retries are the caller's.
        """
        ip = device.ip
        forced = device.protocol if device.protocol in ("https", "http") else None
        cache = self._protocol_cache
        cached = cache.get(ip)

        candidates = []
        if forced:
            candidates = [forced]
        elif cached:
            candidates = [cached, "http" if cached == "https" else "https"]
        else:
            candidates = ["https", "http"]

        errors = []
        for proto in candidates:
            start = time.monotonic()
            try:
                # Reachability is a TCP connect, never ICMP.
                with socket.create_connection((ip, device.port), timeout=CONNECT_TIMEOUT_SEC):
                    pass
                body = self._request_once(ip, device.port, proto, device.username,
                                          device.password, path, data)
                latency_ms = int((time.monotonic() - start) * 1000)
                cache[ip] = proto
                return body, proto, latency_ms
            except (URLError, HTTPError, ssl.SSLError, socket.timeout, OSError) as e:
                # An auth rejection is protocol-independent; trying the other
                # protocol would only bury it under a 400.
                if isinstance(e, HTTPError) and e.code in (401, 403):
                    raise
                errors.append((proto, e))
                continue

        if not errors:
            raise RuntimeError("codec request failed")
        if len(errors) == 1:
            raise errors[0][1]
        raise CodecTransportError(
            "; ".join(f"{proto}: {type(e).__name__}: "
                      f"{getattr(e, 'reason', e)}" for proto, e in errors))

    def get(self, device: DeviceConfig, path):
        """GET a read-only path -> (body, protocol_used, latency_ms), or
        raises."""
        return self._request(device, path)

    def fetch_status_xml(self, device: DeviceConfig):
        """Returns (xml_bytes, protocol_used, latency_ms) or raises."""
        return self.get(device, "/getxml?location=/Status")

    # The per-stream counters live under /Status/MediaChannels on CE and
    # under /Status/Diagnostics on TC7, whose MediaChannels has none.
    MEDIA_STATS_LOCATIONS = ("/Status/MediaChannels", "/Status/Diagnostics")

    def media_loss_pct(self, device: DeviceConfig):
        """Worst packet loss (%) the room is receiving in its calls over the
        codec's last interval, or None when it reports no counters."""
        for location in self.MEDIA_STATS_LOCATIONS:
            body, _proto, _latency = self.get(device,
                                              f"/getxml?location={location}")
            loss = self.parse_media_loss(body)
            if loss is not None:
                return loss
        return None

    @staticmethod
    def parse_media_loss(xml_bytes):
        """Worst receive loss (%) across the incoming streams in a CE
        /Status/MediaChannels or TC7 /Status/Diagnostics document.

        A stream is incoming when its channel says so (CE `Direction`) or is
        named so (TC7 `Incoming*Channel`). A stream that carried nothing
        last interval (sharing off) is skipped, and no reading is None,
        never zero.
        """
        root = ET.fromstring(xml_bytes)
        parent = {child: node for node in root.iter() for child in node}
        local = lambda node: node.tag.split("}")[-1]   # noqa: E731

        def child_text(node, name):
            for child in node:
                if local(child) == name and child.text:
                    return child.text.strip()
            return None

        readings = []
        for netstat in root.iter():
            if local(netstat) != "Netstat":
                continue
            channel = parent.get(netstat)
            if channel is None:
                continue
            incoming = (local(channel).startswith("Incoming")
                        or (child_text(channel, "Direction") or "").lower()
                        == "incoming")
            if not incoming:
                continue
            try:
                lost = int(child_text(netstat, "LastIntervalLost"))
                received = int(child_text(netstat, "LastIntervalReceived"))
            except (TypeError, ValueError):
                continue
            if lost < 0 or received < 0 or lost + received == 0:
                continue
            readings.append(100.0 * lost / (lost + received))
        return max(readings, default=None)

    # -- commands (/putxml) -------------------------------------------
    # Same XML on TC7 and CE; the response's *Result carries status="OK"
    # or status="Error" with a Reason/Description child.

    def post_command(self, device: DeviceConfig, xml_str: str) -> bytes:
        """POST a command document to /putxml; returns raw response bytes.
        Callers check for rejection with _check_command_response."""
        body, _proto, _latency = self._request(device, "/putxml",
                                               data=xml_str.encode("utf-8"))
        return body

    @classmethod
    def _check_command_response(cls, response_bytes, context):
        """Raise CodecCommandError if any element carries status="Error" or
        the response does not parse; return the parsed root otherwise."""
        try:
            root = ET.fromstring(response_bytes)
        except ET.ParseError as e:
            raise CodecCommandError(f"{context}: unparseable response from codec") from e
        for node in root.iter():
            if node.get("status", "").lower() == "error":
                reason = cls._find_text(node, {"Reason", "Description", "Cause"})
                raise CodecCommandError(f"{context}: {reason or 'codec returned Error'}")
        return root

    def dial(self, device: DeviceConfig, number: str, protocol: str = "Sip"):
        """xCommand Dial — returns {"call_id": str|None, "conference_id":
        str|None}. call_id keys later status queries and the disconnect."""
        xml = (
            "<Command><Dial command=\"True\">"
            f"<Number>{_xml_escape(number)}</Number>"
            f"<Protocol>{_xml_escape(protocol)}</Protocol>"
            "</Dial></Command>"
        )
        try:
            root = self._check_command_response(
                self.post_command(device, xml),
                f"Dial {mask_zoom_host_key(number)}")
        except CodecCommandError as exc:
            # A codec can echo the dial string in its rejection reason too.
            raise CodecCommandError(mask_zoom_host_key(str(exc))) from None
        return {
            "call_id": self._find_text(root, {"CallId"}),
            "conference_id": self._find_text(root, {"ConferenceId"}),
        }

    def mute_microphones(self, device: DeviceConfig):
        """xCommand Audio Microphones Mute: the touch panel's own mute."""
        xml = ("<Command><Audio><Microphones>"
               "<Mute command=\"True\"/>"
               "</Microphones></Audio></Command>")
        self._check_command_response(
            self.post_command(device, xml), "Audio Microphones Mute")
        return True

    def disconnect_call(self, device: DeviceConfig, call_id=None):
        """xCommand Call Disconnect [CallId: n]. Without call_id it falls
        back to DisconnectAll, which some TC versions need; a DL codec only
        ever carries the class call."""
        inner = f"<CallId>{_xml_escape(str(call_id))}</CallId>" if call_id else ""
        xml = f"<Command><Call><Disconnect command=\"True\">{inner}</Disconnect></Call></Command>"
        try:
            self._check_command_response(
                self.post_command(device, xml), "Call Disconnect")
            return True
        except CodecCommandError:
            if call_id:
                raise
        xml = "<Command><Call><DisconnectAll command=\"True\"/></Call></Command>"
        self._check_command_response(
            self.post_command(device, xml), "Call DisconnectAll")
        return True

    # -- XML parsing -------------------------------------------------

    @staticmethod
    def _find_text(elem, tag_names):
        """Text of the first non-empty element in elem's subtree whose local
        tag is in tag_names."""
        for node in elem.iter():
            local = node.tag.split("}")[-1]  # strip any namespace
            if local in tag_names and node.text and node.text.strip():
                return node.text.strip()
        return None

    @staticmethod
    def _find_element(elem, tag_name):
        """The first element in ``elem``'s subtree with this local tag."""
        for node in elem.iter():
            if node.tag.split("}")[-1] == tag_name:
                return node
        return None

    @classmethod
    def parse_status(cls, xml_bytes):
        """Parse a /Status XML document into a plain dict, handling TC and
        CE layouts defensively. Returns dict with keys:
            model, sw_version, uptime_sec, calls (list of dict),
            sip_registered (bool/None), sip_uri (str/None),
            h323_registered (bool/None),
            diagnostics_warning (bool),
            diagnostics_messages (list of {level, type, description})
        """
        root = ET.fromstring(xml_bytes)

        if root.tag.split("}")[-1] != "Status":
            # A proxy/login/error page can be well-formed XML. It is not
            # evidence that the codec has no calls; monitoring must retain
            # its current ownership and retry the unavailable observation.
            raise ET.ParseError("expected a codec Status document")

        # Cameras and CDP neighbours carry Model/Version before SystemUnit,
        # so identity reads SystemUnit when present.
        system_unit = cls._find_element(root, "SystemUnit")
        if system_unit is not None:
            model = cls._find_text(system_unit, {"ProductId", "Model"})
            software = cls._find_element(system_unit, "Software")
            if software is not None:
                sw_version = cls._find_text(software, {"Version", "SoftwareVersion"})
            else:
                sw_version = cls._find_text(system_unit, {"SoftwareVersion", "Version"})
        else:
            model = cls._find_text(root, {"ProductId", "Model"})
            sw_version = cls._find_text(root, {"Version", "SoftwareVersion"})
        uptime_raw = cls._find_text(root, {"Uptime"})
        uptime_sec = None
        if uptime_raw is not None:
            try:
                uptime_sec = int(uptime_raw)
            except ValueError:
                uptime_sec = None

        calls = []
        for node in root.iter():
            local = node.tag.split("}")[-1]
            if local != "Call":
                continue
            # Skip the wrapper Call that holds Call[n] entries.
            if any(child.tag.split("}")[-1] == "Call" for child in node):
                continue
            remote = cls._find_text(node, {"RemoteNumber", "CallbackNumber", "RemoteURI"})
            if remote is None:
                continue
            duration = cls._find_text(node, {"Duration"})
            direction = cls._find_text(node, {"Direction"})
            status = cls._find_text(node, {"Status"})
            protocol = cls._find_text(node, {"Protocol"})
            calls.append({
                "remote": remote,
                "duration": duration,
                "direction": direction,
                "status": status,
                "protocol": protocol,
                # The item attribute is the CallId Disconnect takes.
                "call_id": node.get("item"),
            })

        # Registration reads the direct Status child of Registration or
        # Gatekeeper outside Experimental: SIP/Proxy/Status and TC7's
        # Experimental echo come first in document order.
        parent_map = {child: parent for parent in root.iter() for child in parent}

        def _under_experimental(node):
            cur = node
            while cur in parent_map:
                cur = parent_map[cur]
                if cur.tag.split("}")[-1] == "Experimental":
                    return True
            return False

        def _direct_status(node):
            for child in node:
                if child.tag.split("}")[-1] == "Status" and child.text and child.text.strip():
                    return child.text.strip()
            return None

        sip_registered = None
        sip_uri = None
        for node in root.iter():
            if node.tag.split("}")[-1] == "Registration" and not _under_experimental(node):
                txt = _direct_status(node)
                if txt:
                    sip_registered = txt.lower() in ("registered", "registration")
                for child in node:
                    if child.tag.split("}")[-1] == "URI" and child.text and child.text.strip():
                        sip_uri = child.text.strip()
                if sip_registered is not None:
                    break

        if sip_uri is None:
            for node in root.iter():
                if node.tag.split("}")[-1] == "SIP" and not _under_experimental(node):
                    for child in node:
                        if child.tag.split("}")[-1] == "URI" and child.text and child.text.strip():
                            sip_uri = child.text.strip()
                            break
                    if sip_uri is not None:
                        break

        h323_registered = None
        for node in root.iter():
            if node.tag.split("}")[-1] == "Gatekeeper" and not _under_experimental(node):
                txt = _direct_status(node)
                if txt:
                    h323_registered = txt.lower() in ("registered",)
                    break

        # Diagnostics (CE only): any Level of Warning or Error, with the
        # message's optional Type/Description/References alongside.
        diagnostics_warning = False
        diagnostics_messages = []
        for node in root.iter():
            local = node.tag.split("}")[-1]
            if local != "Level":
                continue
            if not (node.text and node.text.strip().lower() in ("warning", "error")):
                continue
            diagnostics_warning = True
            msg = parent_map.get(node)
            detail = {"level": node.text.strip().title(), "type": None, "description": None}
            references = None
            if msg is not None:
                for child in msg:
                    ctag = child.tag.split("}")[-1]
                    if not (child.text and child.text.strip()):
                        continue
                    text = child.text.strip()
                    if ctag == "Type" and detail["type"] is None:
                        detail["type"] = text
                    elif ctag == "Description" and detail["description"] is None:
                        detail["description"] = text
                    elif ctag == "References" and references is None:
                        references = text
            # Some CE builds omit Description; References is the fallback.
            if detail["description"] is None:
                detail["description"] = references
            diagnostics_messages.append(detail)

        return {
            "model": model,
            "sw_version": sw_version,
            "uptime_sec": uptime_sec,
            "calls": calls,
            "sip_registered": sip_registered,
            "sip_uri": sip_uri,
            "h323_registered": h323_registered,
            "diagnostics_warning": diagnostics_warning,
            "diagnostics_messages": diagnostics_messages,
        }
