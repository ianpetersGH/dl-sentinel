"""Report where private fleet data shows up in the rest of the tree (#475).

Compare a source tree against a private reference kept outside the tree.
Use --public to reject deployment files. Without a reference the checker
can only compare against values present locally.

``credential``       a password, token, secret, PIN or passcode value
``dial-string``      a scheduled destination (Zoom passcodes and host keys
                     ride inside them)
``fleet-name``       a device name or serial, a device ``school`` value, a
                     display name, a VMR or outside-destination name, a
                     tutoring district or tutor
``email``            an address found in the fleet data
``address``          a fleet IP or host name, or any IPv4 address inside a
                     fleet private network
``deployment-word``  an organisation word: the labels of the fleet's own
                     domains and optional locally supplied word hashes.

It never prints a value it found: only the file, the line and the category.
It exits 0 unless ``--strict`` is given and something was found.

    python3 tools/dev/check_public_tree.py
    python3 tools/dev/check_public_tree.py --summary
    python3 tools/dev/check_public_tree.py --public --strict --reference /private/site
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import ipaddress
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The private fleet data: read as the source of sensitive values and never
# scanned, because it *is* the data. #474 moves it out of the tree.
FLEET_FILES = ("sentinel_config.json",)
FLEET_DIRS = ("schedule/", "codec_configs/")

# Words #473 asks the tree to be free of, as sha256 of the lower-case word,
# so the gate itself names nothing. A hit is a letter run that starts after
# a non-letter and begins with the word, like #473's grep
# ``(^|[^a-z])(word)``.
WORD_HASHES = frozenset()  # Optional private list supplied by the reviewer.

# Domains in the fleet data that belong to vendors and public services,
# not to the deployment.
PUBLIC_DOMAINS = frozenset({
    "zoom.us", "zoomcrc.com", "zoomgov.com", "ntp.org", "cisco.com",
    "webex.com", "google.com", "gmail.com", "microsoft.com", "outlook.com",
    "example.com", "example.org", "example.net", "pexip.com", "pexip.me",
    "tandberg.com", "apple.com", "windows.com", "nist.gov", "navy.mil",
})

# Top-level domains a fleet host name can end in. Anything else that looks
# like ``a.b`` is a file name or a dotted key, not a host.
HOST_TLDS = frozenset({
    "org", "com", "net", "edu", "gov", "mil", "us", "io", "info", "biz", "local", "lan", "internal",
})

SECRET_KEY = re.compile(r"(pass(word|code)?|secret|token|api_?key|host_?key|hash|pin)$", re.I)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
HOST = re.compile(r"(?<![\w.-])((?:[a-z0-9-]+\.)+[a-z]{2,})(?![\w-])", re.I)
LETTERS = re.compile(r"(?<![a-z])[a-z]+")

MIN_SECRET = 6
MIN_NAME = 4


def sha(word: str) -> str:
    return hashlib.sha256(word.lower().encode()).hexdigest()


class Values:
    """The sensitive values, by category."""

    def __init__(self) -> None:
        self.literal: dict[str, set[str]] = defaultdict(set)   # case-sensitive substrings
        self.names: set[str] = set()                           # case-sensitive whole words
        self.emails: set[str] = set()
        self.hosts: set[str] = set()
        self.ips: set[str] = set()
        self.networks: set[ipaddress.IPv4Network] = set()
        self.words: set[str] = set()
        self.word_hashes: set[str] = set(WORD_HASHES)

    def secret(self, value, category: str = "credential") -> None:
        if isinstance(value, str) and len(value.strip()) >= MIN_SECRET and not value.startswith("${"):
            self.literal[category].add(value.strip())

    def name(self, value) -> None:
        if isinstance(value, str) and len(value.strip()) >= MIN_NAME:
            self.names.add(value.strip())

    def text(self, value) -> None:
        """Pick addresses, emails and fleet domains out of any fleet text."""
        if not isinstance(value, str):
            return
        for email in EMAIL.findall(value):
            self.emails.add(email.lower())
            self.domain(email.split("@", 1)[1])
        for ip in IPV4.findall(value):
            self.ip(ip)
        for host in HOST.findall(value):
            if not IPV4.fullmatch(host):
                self.domain(host)

    def ip(self, value: str) -> None:
        try:
            addr = ipaddress.IPv4Address(value)
        except ValueError:
            return
        if addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_multicast or addr.is_reserved:
            return
        if any(addr in net for net in DOC_NETS):
            return
        self.ips.add(value)
        if addr.is_private:
            self.networks.add(ipaddress.IPv4Network(f"{value}/16", strict=False))

    def domain(self, host: str) -> None:
        host = host.lower().strip(".")
        labels = host.split(".")
        if len(labels) < 2 or labels[-1].isdigit():
            return
        base = ".".join(labels[-2:])
        if base in PUBLIC_DOMAINS or labels[-1] not in HOST_TLDS:
            return
        self.hosts.add(host)
        if len(labels[-2]) >= MIN_NAME:
            self.words.add(labels[-2])


DOC_NETS = tuple(ipaddress.IPv4Network(n) for n in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "0.0.0.0/8", "255.0.0.0/8",
))


def walk_json(node, values: Values, key: str = "") -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            walk_json(v, values, str(k))
    elif isinstance(node, list):
        for item in node:
            walk_json(item, values, key)
    elif isinstance(node, str):
        if SECRET_KEY.search(key):
            values.secret(node)
        else:
            values.text(node)


def collect(root: Path) -> Values:
    values = Values()
    config_path = root / "sentinel_config.json"
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
        walk_json(config, values)
        for device in config.get("devices", []) or []:
            values.name(device.get("name"))
            values.name(device.get("school"))
            values.name(device.get("asset_id"))
            values.name(device.get("sip_uri"))
            if device.get("ip"):
                values.ip(str(device["ip"]))
        for alias, label in (config.get("display_names") or {}).items():
            values.name(alias)
            values.name(label)
    for path in sorted((root / "schedule").rglob("*.csv")) if (root / "schedule").is_dir() else ():
        collect_csv(path, values)
    codec_dir = root / "codec_configs"
    if codec_dir.is_dir():
        manifest = codec_dir / "_manifest.json"
        if manifest.exists():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            for name, device in (data.get("devices") or {}).items():
                values.name(name)
                values.name(device.get("school"))
                values.ip(str(device.get("ip") or ""))
        for path in sorted(codec_dir.glob("*.txt")):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("# serial:"):
                    values.secret(line.split(":", 1)[1].strip(), "fleet-name")
                elif not line.startswith("#"):
                    values.text(line)
    return values


def collect_csv(path: Path, values: Values) -> None:
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        return
    header = [h.strip().lower() for h in rows[0]]
    tutoring = "tutoring" in path.parts
    for row in rows[1:]:
        for col, cell in enumerate(row):
            cell = cell.strip()
            name = header[col] if col < len(header) else ""
            values.text(cell)
            if SECRET_KEY.search(name):
                values.secret(cell)
            elif name == "destination" and "@" in cell:
                values.secret(cell, "dial-string")
            elif path.name in ("rooms.csv", "outside_destinations.csv") and name == "name":
                values.name(cell)
        label = row[0].strip().lower() if tutoring and row else ""
        if label in ("district:", "virtual tutor:") and len(row) > 1:
            values.name(row[1].strip())
        elif label == "zoom link:" and len(row) > 1:
            values.secret(row[1].strip(), "dial-string")


def tracked_files(root: Path, include_site=False) -> list[Path]:
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
        names = [n for n in out.stdout.decode().split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        names = [p.relative_to(root).as_posix() for p in root.rglob("*")
                 if p.is_file() and ".git" not in p.parts]
    return [root / n for n in sorted(names) if include_site or not is_fleet(n)]


def is_fleet(rel: str) -> bool:
    return rel in FLEET_FILES or rel.startswith(FLEET_DIRS)


class Matcher:
    def __init__(self, values: Values) -> None:
        self.values = values
        self.literal = {cat: sorted(vals, key=len, reverse=True) for cat, vals in values.literal.items()}
        names = sorted(values.names, key=len, reverse=True)
        self.name_re = (re.compile(r"(?<![\w])(?:" + "|".join(map(re.escape, names)) + r")(?![\w])")
                        if names else None)
        hosts = sorted(values.hosts, key=len, reverse=True)
        self.host_re = (re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, hosts)) + r")(?![\w-])", re.I)
                        if hosts else None)
        self.word_lengths = sorted({len(w) for w in values.words})
        self.hash_lengths = range(3, 21)

    def categories(self, line: str) -> set[str]:
        found: set[str] = set()
        for cat, vals in self.literal.items():
            if any(v in line for v in vals):
                found.add(cat)
        if self.name_re and self.name_re.search(line):
            found.add("fleet-name")
        low = line.lower()
        if "@" in line and any(e in low for e in self.values.emails):
            found.add("email")
        if self.host_re and self.host_re.search(line):
            found.add("address")
        for ip in IPV4.findall(line):
            if ip in self.values.ips or self.in_fleet_net(ip):
                found.add("address")
                break
        if self.has_word(low):
            found.add("deployment-word")
        return found

    def in_fleet_net(self, ip: str) -> bool:
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return False
        return any(addr in net for net in self.values.networks)

    def has_word(self, low: str) -> bool:
        words = self.values.words
        for match in LETTERS.finditer(low):
            run = match.group(0)
            if any(run[:n] in words for n in self.word_lengths if len(run) >= n):
                return True
            for n in self.hash_lengths:
                if len(run) < n:
                    break
                if sha(run[:n]) in self.values.word_hashes:
                    return True
        return False


def scan(root: Path, values: Values) -> list[tuple[str, int, list[str]]]:
    matcher = Matcher(values)
    findings = []
    for path in tracked_files(root):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:4096]:
            continue
        rel = path.relative_to(root).as_posix()
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            cats = matcher.categories(line)
            if cats:
                findings.append((rel, number, sorted(cats)))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="checkout to scan (default: this one)")
    parser.add_argument("--strict", action="store_true", help="exit 1 if anything is found")
    parser.add_argument("--summary", action="store_true", help="print only the counts")
    parser.add_argument("--reference", type=Path, help="Private reference kept outside the candidate")
    parser.add_argument("--public", action="store_true", help="Reject site inputs in the candidate")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    if args.public:
        forbidden = [p for p in tracked_files(root, include_site=True)
                     if is_fleet(p.relative_to(root).as_posix())
                     or p.name in {".mcp.json", ".env", "closings.local.json", "lab.env"}
                     or p.suffix in {".db", ".sqlite", ".pem", ".key", ".zip"}]
        if forbidden:
            print(f"Refusing {len(forbidden)} site or binary file(s).", file=sys.stderr)
            return 1
    if args.reference:
        required = ["sentinel_config.json", "schedule/classes.csv", "codec_configs/_manifest.json"]
        if not all((args.reference / name).is_file() for name in required):
            parser.error("Incomplete private reference")
    values = collect(args.reference or root)
    findings = scan(root, values)

    if not args.summary:
        for rel, number, cats in findings:
            print(f"{rel}:{number}: {', '.join(cats)}")
    by_cat = Counter(cat for _, _, cats in findings for cat in cats)
    by_area = Counter(rel.split("/", 1)[0] if "/" in rel else rel for rel, _, _ in findings)
    files = len({rel for rel, _, _ in findings})
    print(f"\n{len(findings)} line(s) in {files} file(s)", file=sys.stderr if not args.summary else sys.stdout)
    out = sys.stdout if args.summary else sys.stderr
    for cat, count in sorted(by_cat.items()):
        print(f"  {cat}: {count}", file=out)
    print("  by area: " + ", ".join(f"{a} {c}" for a, c in by_area.most_common()), file=out)
    return 1 if args.strict and findings else 0


if __name__ == "__main__":
    sys.exit(main())
