"""The laptop side of agent-driven upgrades (#551), used by the MCP
adapter: find the release package, describe it, sign and send requests.

Standard library only, like the rest of the adapter.
"""

import hashlib
import json
import os
import uuid
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError

from .. import http
from . import github
from . import patches as patch_mod
from . import signing
from .stage import PACKAGE_ROOT

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PACKAGE = REPO_ROOT / "dist" / "DLSentinel-Windows.zip"
REPO_CONFIG = REPO_ROOT / "sentinel_config.json"
DEPLOY_TOKEN_ENV = "DL_SENTINEL_DEPLOY_TOKEN"


class DeployError(RuntimeError):
    pass


def resolve_deploy_token(explicit=None, env=None, config_path=None):
    """--deploy-token, then $DL_SENTINEL_DEPLOY_TOKEN, then web.deploy_token
    in the repository's sentinel_config.json (the fleet's real config)."""
    env = os.environ if env is None else env
    for candidate in (explicit, env.get(DEPLOY_TOKEN_ENV)):
        if candidate and candidate.strip():
            return candidate.strip()
    try:
        web = json.loads(Path(config_path or REPO_CONFIG).read_text(
            "utf-8")).get("web") or {}
        token = (web.get("deploy_token") or "").strip()
    except (OSError, ValueError, AttributeError):
        token = ""
    return token or None


def describe_package(path=None, version=None):
    """(bytes, manifest, patches) for the release zip at `path`."""
    path = Path(path) if path else DEFAULT_PACKAGE
    if not path.is_file():
        raise DeployError(f"No package at {path}. Build it first "
                          "(tools/package_windows.py).")
    data = path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        try:
            info = json.loads(archive.read(
                f"{PACKAGE_ROOT}/sentinel/build_info.json"))
        except (KeyError, ValueError) as e:
            raise DeployError(f"{path.name} has no build_info.json") from e
        patches = []
        prefix = f"{PACKAGE_ROOT}/{patch_mod.PATCH_DIR}/"
        for name in sorted(archive.namelist()):
            if name.startswith(prefix) and name.endswith(".json"):
                patches.append(json.loads(archive.read(name)))
    if version and info.get("version") != version.lstrip("v"):
        raise DeployError(f"{path.name} is {info.get('version')}, not "
                          f"{version}. Build {version} first.")
    if info.get("dirty"):
        raise DeployError(f"{path.name} was built from uncommitted code "
                          f"({info.get('commit')}); build from the tag.")
    manifest = {"version": info.get("version"), "commit": info.get("commit"),
                "built_at": info.get("built_at"), "dirty": bool(info.get("dirty")),
                "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    return data, manifest, patches


def laptop_values(patches, config_path=None):
    """The values the patches' ${laptop:...} placeholders need, read from
    the laptop's config, as a nested dict. Missing ones are left out (the
    server flags them)."""
    try:
        config = json.loads(Path(config_path or REPO_CONFIG).read_text("utf-8"))
    except (OSError, ValueError):
        config = {}
    out = {}
    for path in patch_mod.laptop_paths(patches):
        value = patch_mod.get_path(config, path)
        if value is patch_mod.MISSING:
            continue
        node = out
        parts = path.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return out


def multipart(fields, files):
    """(body, content type). `files`: {name: (filename, bytes)}."""
    boundary = "sentinel-" + uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks += [f"--{boundary}\r\n".encode(),
                   f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                   str(value).encode("utf-8"), b"\r\n"]
    for name, (filename, content) in files.items():
        chunks += [f"--{boundary}\r\n".encode(),
                   (f'Content-Disposition: form-data; name="{name}"; '
                    f'filename="{filename}"\r\n').encode(),
                   b"Content-Type: application/zip\r\n\r\n", content, b"\r\n"]
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class DeployClient:
    def __init__(self, base_url, token, transport=http.call, timeout=300,
                 releases=None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport
        self.timeout = timeout
        # Where a version's package comes from first (#583 B1).
        self.releases = releases if releases is not None else \
            github.GitHubReleases()

    def request(self, method, path, json_body=None, raw=None,
                content_type=None):
        if not self.token:
            raise DeployError(
                "No deploy token: set DL_SENTINEL_DEPLOY_TOKEN or "
                "web.deploy_token in the repository's sentinel_config.json.")
        data = raw if raw is not None else (
            json.dumps(json_body).encode("utf-8") if json_body is not None
            else b"")
        headers = {"Accept": "application/json",
                   signing.HEADER: signing.make_header(
                       self.token, method, path, data)}
        if raw is not None:
            headers["Content-Type"] = content_type
        elif json_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            _status, _headers, body = self.transport(
                method, self.base_url + path, headers=headers,
                data=data if method != "GET" else None,
                timeout=self.timeout)
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise DeployError(f"{method} {path} -> HTTP {exc.code}: "
                              f"{detail}") from exc
        except (URLError, OSError) as exc:
            raise ConnectionError(
                f"{method} {path} -> {exc}. DL Sentinel was not reachable at "
                f"{self.base_url}: this machine must be on the work network "
                "(the VPN cannot reach it).") from exc
        return json.loads(body) if body else {}

    # -- upgrade operations -------------------------------------

    def find_package(self, version=None, package_path=None):
        """(path, source): GitHub's release for `version` first, else the
        laptop's dist/. An explicit package_path is always the laptop
        file. A GitHub release that fails verification raises; only an
        unreachable GitHub or a missing release falls back."""
        if package_path or not version:
            return package_path, {"source": "laptop dist",
                                  "path": str(package_path or DEFAULT_PACKAGE)}
        try:
            return self.releases.fetch(version)
        except github.ReleaseUnavailable as e:
            return None, {"source": "laptop dist", "path": str(DEFAULT_PACKAGE),
                          "fallback_reason": str(e)}

    def prepare(self, version=None, package_path=None, allow_downgrade=False):
        package_path, source = self.find_package(version, package_path)
        try:
            data, manifest, patches = describe_package(package_path, version)
        except DeployError as e:
            if "fallback_reason" not in source:
                raise
            raise DeployError(f"GitHub: {source['fallback_reason']}. "
                              f"Laptop dist/: {e}") from e
        body, ctype = multipart(
            {"manifest": json.dumps(manifest),
             "config_values": json.dumps(laptop_values(patches)),
             "allow_downgrade": "true" if allow_downgrade else "false"},
            {"package": ("DLSentinel-Windows.zip", data)})
        result = self.request("POST", "/api/admin/upgrade/stage", raw=body,
                              content_type=ctype)
        result["package"] = {k: manifest[k] for k in
                             ("version", "commit", "built_at", "sha256", "size")}
        result["package"].update(source)
        return result

    def apply(self, token, allow_outside_window=False,
              simulate_health_failure=False, allow_test_failure=False):
        return self.request("POST", "/api/admin/upgrade/apply", json_body={
            "token": token, "allow_outside_window": bool(allow_outside_window),
            "simulate_health_failure": bool(simulate_health_failure),
            "allow_test_failure": bool(allow_test_failure)})

    def status(self):
        try:
            result = self.request("GET", "/api/admin/upgrade/status")
        except ConnectionError as e:
            return {"reachable": False, "detail": str(e)}
        result["reachable"] = True
        return result

    def clear(self, upgrade_id, reason):
        return self.request("POST", "/api/admin/upgrade/clear", json_body={
            "upgrade_id": upgrade_id, "reason": reason})

    def backups(self):
        return self.request("GET", "/api/admin/upgrade/backups")

    def rollback(self, backup_id, allow_outside_window=False):
        return self.request("POST", "/api/admin/upgrade/rollback", json_body={
            "backup_id": backup_id,
            "allow_outside_window": bool(allow_outside_window)})

    # -- config-only changes (#583 C2): live, no restart ------------------

    def prepare_config_change(self, operations, description=None):
        """Dry-run `operations` (config_patches/ ops) against the live
        config. ${laptop:...} values come from the laptop's config."""
        # A malformed list goes to the server as is; its 400 names the fault.
        well_formed = isinstance(operations, list) and all(
            isinstance(op, dict) for op in operations)
        values = laptop_values([{"ops": operations}]) if well_formed else {}
        return self.request("POST", "/api/admin/config/prepare", json_body={
            "operations": operations, "description": description or "",
            "config_values": values})

    def apply_config_change(self, token):
        return self.request("POST", "/api/admin/config/apply",
                            json_body={"token": token})
