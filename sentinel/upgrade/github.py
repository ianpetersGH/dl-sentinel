"""The release package GitHub's Release Package workflow built (#583 B1),
for upgrade_prepare on the laptop.

For a configured repository every API call carries a token: $GITHUB_TOKEN,
$GH_TOKEN, else `gh auth token`. Asset downloads redirect from
api.github.com to a separate host; the redirect is followed here, without
the token, because urllib would forward it.

Two kinds of failure, kept apart on purpose:
- ReleaseUnavailable: GitHub cannot be reached, or has no such release or
  assets. The caller falls back to the laptop's dist/.
- DeployError: GitHub has the release but it does not verify (hash, size,
  dirty build, commit). That refuses; falling back would hide it.

Standard library only, like the rest of the adapter.
"""

import hashlib
import json
import os
import subprocess
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit

from .. import http
from .stage import MAX_UPLOAD, PACKAGE_ROOT

REPO = os.getenv("DL_SENTINEL_RELEASE_REPO", "").strip()
API = "https://api.github.com"
ZIP_NAME = "DLSentinel-Windows.zip"
MANIFEST_NAME = "DLSentinel-Windows.manifest.json"
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CACHE_DIR = REPO_ROOT / "dist" / "github"
API_TIMEOUT = 20
DOWNLOAD_TIMEOUT = 300
MAX_REDIRECTS = 3
ASSET_HOSTS = {"api.github.com", "github.com", "objects.githubusercontent.com",
               "release-assets.githubusercontent.com"}


class ReleaseUnavailable(Exception):
    """GitHub could not supply the release; use the laptop's dist/."""


def github_token(env=None, run=subprocess.run):
    env = os.environ if env is None else env
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if (env.get(name) or "").strip():
            return env[name].strip()
    try:
        done = run(["gh", "auth", "token"], capture_output=True, text=True,
                   timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    token = (done.stdout or "").strip() if done.returncode == 0 else ""
    return token or None


def _same_commit(short, full):
    """build_info carries `git rev-parse --short` (7+ hex digits); the API
    gives the full 40. A short string under 7 proves nothing."""
    short, full = (short or "").strip().lower(), (full or "").strip().lower()
    return len(short) >= 7 and len(full) == 40 and full.startswith(short)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


class GitHubReleases:
    def __init__(self, transport=http.call, token=None, cache_dir=None,
                 repo=REPO, env=None, run=subprocess.run):
        self.transport = transport
        self._token = token
        self.cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
        self.repo = repo
        self.env = env
        self.run = run

    # -- HTTP --------------------------------------------------------------

    def _get(self, url, accept, timeout, token):
        """GET with redirects followed by hand: the token goes to
        api.github.com only, never to the host a redirect names."""
        api_host = urlsplit(API).netloc
        for _ in range(MAX_REDIRECTS + 1):
            target = urlsplit(url)
            if (target.scheme != "https" or target.hostname not in ASSET_HOSTS
                    or target.username or target.password or target.port not in (None, 443)):
                raise ReleaseUnavailable("refusing an unapproved GitHub download target")
            headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28",
                       "User-Agent": "dl-sentinel-upgrade"}
            if urlsplit(url).netloc == api_host:
                headers["Authorization"] = f"Bearer {token}"
            try:
                status, resp_headers, body = self.transport(
                    "GET", url, headers=headers, timeout=timeout,
                    follow_redirects=False, max_bytes=(MAX_UPLOAD
                    if accept == "application/octet-stream" else http.MAX_RESPONSE_BYTES))
            except HTTPError as exc:
                if exc.code == 404:
                    raise ReleaseUnavailable(f"{url} -> HTTP 404") from exc
                raise ReleaseUnavailable(
                    f"GitHub answered HTTP {exc.code} for {url}") from exc
            except (URLError, OSError) as exc:
                raise ReleaseUnavailable(
                    f"could not reach {urlsplit(url).netloc}: {exc}") from exc
            if 300 <= status < 400:
                location = (resp_headers or {}).get("Location")
                if not location:
                    raise ReleaseUnavailable(f"{url} redirected nowhere")
                url = urljoin(url, location)
                if urlsplit(url).scheme != "https":
                    raise ReleaseUnavailable(f"refusing a non-https redirect "
                                             f"to {url}")
                continue
            return body
        raise ReleaseUnavailable(f"too many redirects from {url}")

    def _api_json(self, path, token):
        body = self._get(f"{API}{path}", "application/vnd.github+json",
                         API_TIMEOUT, token)
        try:
            return json.loads(body)
        except ValueError as exc:
            raise ReleaseUnavailable(f"GitHub sent unreadable JSON for "
                                     f"{path}") from exc

    def _asset(self, asset, token):
        return self._get(asset["url"], "application/octet-stream",
                         DOWNLOAD_TIMEOUT, token)

    # -- the release -------------------------------------------------------

    def fetch(self, version):
        """Download and verify the release for `version` ("2.15.0" or
        "v2.15.0"). Returns (path to the cached zip, a description for the
        result). Raises ReleaseUnavailable or DeployError."""
        from .client import DeployError
        version = version.strip().lstrip("v")
        tag = f"v{version}"
        if not self.repo:
            raise ReleaseUnavailable("Set DL_SENTINEL_RELEASE_REPO to owner/repository or use dist/")
        token = self._token or github_token(self.env, self.run)
        if not token:
            raise ReleaseUnavailable(
                "no GitHub token ($GITHUB_TOKEN, $GH_TOKEN or `gh auth "
                "login`)")
        try:
            release = self._api_json(
                f"/repos/{self.repo}/releases/tags/{tag}", token)
        except ReleaseUnavailable as exc:
            raise ReleaseUnavailable(f"no GitHub release {tag} ({exc})") \
                from exc
        assets = {a.get("name"): a for a in release.get("assets") or []
                  if isinstance(a, dict) and a.get("url")}
        missing = [n for n in (ZIP_NAME, MANIFEST_NAME) if n not in assets]
        if missing:
            raise ReleaseUnavailable(f"GitHub release {tag} has no "
                                     f"{', '.join(missing)}")

        try:
            manifest = json.loads(self._asset(assets[MANIFEST_NAME], token))
        except ValueError as exc:
            raise DeployError(f"{tag}'s {MANIFEST_NAME} on GitHub is not "
                              "JSON") from exc
        if not isinstance(manifest, dict):
            raise DeployError(f"{tag}'s {MANIFEST_NAME} on GitHub is not "
                              "an object")
        tag_commit = self._api_json(
            f"/repos/{self.repo}/commits/{tag}", token).get("sha")

        def refuse(why):
            return DeployError(f"GitHub release {tag} does not verify: {why}."
                               " Not falling back to the laptop's dist/.")

        if manifest.get("version") != version:
            raise refuse(f"its manifest says {manifest.get('version')}")
        if manifest.get("dirty"):
            raise refuse(f"built from uncommitted code "
                         f"({manifest.get('commit')})")
        if not _same_commit(manifest.get("commit"), tag_commit):
            raise refuse(f"built from {manifest.get('commit')}, but {tag} "
                         f"is {(tag_commit or '?')[:12]}")
        if assets[ZIP_NAME].get("size") not in (None, manifest.get("size")):
            raise refuse(f"the zip asset is {assets[ZIP_NAME].get('size')} "
                         f"bytes, the manifest says {manifest.get('size')}")

        folder = self.cache_dir / version
        path = folder / ZIP_NAME
        cached = path.is_file() and _sha256(path.read_bytes()) == \
            manifest.get("sha256")
        if not cached:
            data = self._asset(assets[ZIP_NAME], token)
            if len(data) != manifest.get("size"):
                raise refuse(f"downloaded {len(data)} bytes, the manifest "
                             f"says {manifest.get('size')}")
            if _sha256(data) != manifest.get("sha256"):
                raise refuse("the zip's sha256 does not match its manifest")
            folder.mkdir(parents=True, exist_ok=True)
            partial = path.with_suffix(".part")
            partial.write_bytes(data)
            partial.replace(path)
            (folder / MANIFEST_NAME).write_text(
                json.dumps(manifest, indent=1) + "\n", "utf-8")

        info = _build_info(path)
        if info.get("version") != version or \
                info.get("commit") != manifest.get("commit"):
            raise refuse(f"the zip's build_info is {info.get('version')} "
                         f"{info.get('commit')}, the manifest "
                         f"{version} {manifest.get('commit')}")
        if info.get("dirty"):
            raise refuse("the zip's build_info says dirty")
        return path, {"source": "github", "release": tag,
                      "url": release.get("html_url"),
                      "tag_commit": tag_commit, "cached": cached,
                      "path": str(path)}


def _build_info(path):
    from .client import DeployError
    try:
        with zipfile.ZipFile(path) as archive:
            return json.loads(archive.read(
                f"{PACKAGE_ROOT}/sentinel/build_info.json"))
    except (KeyError, ValueError, zipfile.BadZipFile) as exc:
        raise DeployError(f"{path} has no readable build_info.json") from exc
