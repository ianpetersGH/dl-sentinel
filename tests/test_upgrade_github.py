"""upgrade_prepare's GitHub release source (#583 B1), against a fake
GitHub: what it downloads, what it refuses, and when it falls back to the
laptop's dist/."""

import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

from upgrade_fixtures import package_zip

from sentinel.upgrade import client as client_mod
from sentinel.upgrade import github
from sentinel.upgrade.client import DeployClient, DeployError

API = "https://api.github.com/repos/demo/sentinel"
ASSETS = "https://release-assets.githubusercontent.com"
FULL = "bbb2222" + "c" * 33


class FakeGitHub:
    """api.github.com plus the asset host, as (method, url) -> answer."""

    def __init__(self, version="2.15.0", commit="bbb2222", dirty=False,
                 tag_commit=FULL, zip_bytes=None, manifest=None):
        self.zip = zip_bytes if zip_bytes is not None else package_zip(
            version=version, commit=commit, dirty=dirty)
        self.manifest = manifest or {
            "version": version, "commit": commit, "dirty": dirty,
            "built_at": "2026-12-03T20:00:00Z",
            "sha256": hashlib.sha256(self.zip).hexdigest(),
            "size": len(self.zip)}
        tag = f"v{version}"
        self.calls = []
        self.routes = {
            f"{API}/releases/tags/{tag}": (200, {}, json.dumps({
                "html_url": f"https://github.com/x/releases/{tag}",
                "assets": [
                    {"name": github.ZIP_NAME, "size": len(self.zip),
                     "url": f"{API}/releases/assets/1"},
                    {"name": github.MANIFEST_NAME, "size": 10,
                     "url": f"{API}/releases/assets/2"}]}).encode()),
            f"{API}/commits/{tag}": (200, {}, json.dumps(
                {"sha": tag_commit}).encode()),
            f"{API}/releases/assets/1": (302, {"Location": f"{ASSETS}/1?sig"},
                                         b""),
            f"{API}/releases/assets/2": (302, {"Location": f"{ASSETS}/2?sig"},
                                         b""),
            f"{ASSETS}/1?sig": (200, {}, self.zip),
            f"{ASSETS}/2?sig": (200, {}, json.dumps(self.manifest).encode()),
        }

    def __call__(self, method, url, headers=None, data=None, timeout=None,
                 follow_redirects=True, max_bytes=None):
        self.calls.append((url, dict(headers or {}), follow_redirects))
        answer = self.routes.get(url)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"{}"))
        return answer


class GitHubSourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.cache = Path(tmp) / "github"

    def releases(self, fake, token="ghp_test"):
        return github.GitHubReleases(transport=fake, repo="demo/sentinel", token=token,
                                     cache_dir=self.cache)

    def test_happy_path_downloads_verifies_and_caches(self):
        fake = FakeGitHub()
        path, source = self.releases(fake).fetch("v2.15.0")
        self.assertEqual(path, self.cache / "2.15.0" / github.ZIP_NAME)
        self.assertEqual(path.read_bytes(), fake.zip)
        self.assertEqual(source["source"], "github")
        self.assertEqual(source["release"], "v2.15.0")
        self.assertEqual(source["tag_commit"], FULL)
        self.assertFalse(source["cached"])
        self.assertTrue((self.cache / "2.15.0" / github.MANIFEST_NAME)
                        .is_file())

    def test_the_token_never_follows_a_redirect_off_api_github_com(self):
        fake = FakeGitHub()
        self.releases(fake).fetch("2.15.0")
        for url, headers, follow in fake.calls:
            self.assertFalse(follow, url)       # redirects are ours to follow
            if url.startswith(ASSETS):
                self.assertNotIn("Authorization", headers, url)
                self.assertEqual(headers["Accept"], "application/octet-stream")
            else:
                self.assertEqual(headers["Authorization"], "Bearer ghp_test")
        self.assertTrue(any(u.startswith(ASSETS) for u, _h, _f in fake.calls))

    def test_a_cached_zip_with_the_right_hash_is_not_downloaded_again(self):
        published = FakeGitHub()
        self.releases(published).fetch("2.15.0")
        # A published release is the same archive across both requests;
        # rebuilding it can change ZIP timestamps across a clock tick.
        fake = FakeGitHub(zip_bytes=published.zip)
        path, source = self.releases(fake).fetch("2.15.0")
        self.assertTrue(source["cached"])
        self.assertNotIn(f"{ASSETS}/1?sig", [u for u, _h, _f in fake.calls])
        self.assertEqual(path.read_bytes(), fake.zip)

    def test_a_cached_zip_with_the_wrong_hash_is_replaced(self):
        folder = self.cache / "2.15.0"
        folder.mkdir(parents=True)
        (folder / github.ZIP_NAME).write_bytes(b"stale")
        fake = FakeGitHub()
        path, source = self.releases(fake).fetch("2.15.0")
        self.assertFalse(source["cached"])
        self.assertEqual(path.read_bytes(), fake.zip)

    def test_a_sha_mismatch_refuses_and_keeps_nothing(self):
        fake = FakeGitHub()
        fake.manifest["sha256"] = "0" * 64
        fake.routes[f"{ASSETS}/2?sig"] = (200, {}, json.dumps(
            fake.manifest).encode())
        with self.assertRaises(DeployError) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn("sha256", str(caught.exception))
        self.assertFalse((self.cache / "2.15.0" / github.ZIP_NAME).exists())

    def test_a_size_mismatch_refuses(self):
        fake = FakeGitHub()
        fake.routes[f"{ASSETS}/1?sig"] = (200, {}, fake.zip + b"x")
        with self.assertRaises(DeployError) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn("bytes", str(caught.exception))

    def test_a_dirty_manifest_refuses(self):
        with self.assertRaises(DeployError) as caught:
            self.releases(FakeGitHub(dirty=True)).fetch("2.15.0")
        self.assertIn("uncommitted", str(caught.exception))

    def test_a_dirty_build_info_refuses(self):
        fake = FakeGitHub(zip_bytes=package_zip(version="2.15.0",
                                                commit="bbb2222", dirty=True))
        with self.assertRaises(DeployError) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn("dirty", str(caught.exception))

    def test_a_build_info_commit_unlike_the_manifest_refuses(self):
        fake = FakeGitHub(zip_bytes=package_zip(version="2.15.0",
                                                commit="ddd4444"))
        with self.assertRaises(DeployError) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn("build_info", str(caught.exception))

    def test_a_build_from_another_commit_than_the_tag_refuses(self):
        with self.assertRaises(DeployError) as caught:
            self.releases(FakeGitHub(tag_commit="e" * 40)).fetch("2.15.0")
        self.assertIn("eeeeeeeeeeee", str(caught.exception))

    def test_a_manifest_for_another_version_refuses(self):
        fake = FakeGitHub()
        fake.manifest["version"] = "2.14.0"
        fake.routes[f"{ASSETS}/2?sig"] = (200, {}, json.dumps(
            fake.manifest).encode())
        with self.assertRaises(DeployError):
            self.releases(fake).fetch("2.15.0")

    def test_short_shas_compare_with_care(self):
        self.assertTrue(github._same_commit("BBB2222", FULL))
        self.assertTrue(github._same_commit("bbb2222c", FULL))
        self.assertFalse(github._same_commit("bbb222", FULL))   # too short
        self.assertFalse(github._same_commit("bbb2222", "bbb2222"))
        self.assertFalse(github._same_commit(None, FULL))
        self.assertFalse(github._same_commit("bbb2223", FULL))

    def test_a_missing_release_is_unavailable(self):
        fake = FakeGitHub()
        with self.assertRaises(github.ReleaseUnavailable) as caught:
            self.releases(fake).fetch("2.16.0")
        self.assertIn("no GitHub release v2.16.0", str(caught.exception))

    def test_a_release_without_a_manifest_is_unavailable(self):
        fake = FakeGitHub()
        url = f"{API}/releases/tags/v2.15.0"
        body = json.loads(fake.routes[url][2])
        body["assets"] = body["assets"][:1]
        fake.routes[url] = (200, {}, json.dumps(body).encode())
        with self.assertRaises(github.ReleaseUnavailable) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn(github.MANIFEST_NAME, str(caught.exception))

    def test_an_unreachable_asset_host_is_unavailable(self):
        fake = FakeGitHub()
        fake.routes[f"{ASSETS}/1?sig"] = URLError("connection reset")
        with self.assertRaises(github.ReleaseUnavailable) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn("release-assets.githubusercontent.com",
                      str(caught.exception))

    def test_a_non_https_redirect_is_unavailable(self):
        fake = FakeGitHub()
        fake.routes[f"{API}/releases/assets/2"] = (
            302, {"Location": "http://example.test/2"}, b"")
        with self.assertRaises(github.ReleaseUnavailable):
            self.releases(fake).fetch("2.15.0")

    def test_asset_redirect_cannot_target_local_or_unapproved_https_hosts(self):
        for url in ("https://127.0.0.1/secret", "https://10.0.0.1/secret",
                    "https://example.invalid/secret",
                    "https://release-assets.githubusercontent.com:8443/secret"):
            with self.subTest(url=url):
                fake = FakeGitHub()
                fake.routes[f"{API}/releases/assets/2"] = (
                    302, {"Location": url}, b"")
                with self.assertRaises(github.ReleaseUnavailable):
                    self.releases(fake).fetch("2.15.0")
                self.assertNotIn(url, [call[0] for call in fake.calls])

    def test_a_refused_token_is_unavailable(self):
        fake = FakeGitHub()
        fake.routes[f"{API}/releases/tags/v2.15.0"] = HTTPError(
            "u", 401, "Bad credentials", {}, io.BytesIO(b"{}"))
        with self.assertRaises(github.ReleaseUnavailable) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn("HTTP 401", str(caught.exception))

    def test_a_redirect_loop_is_unavailable(self):
        fake = FakeGitHub()
        fake.routes[f"{ASSETS}/2?sig"] = (302, {"Location": f"{ASSETS}/2?sig"},
                                          b"")
        with self.assertRaises(github.ReleaseUnavailable) as caught:
            self.releases(fake).fetch("2.15.0")
        self.assertIn("too many redirects", str(caught.exception))

    def test_an_unreadable_manifest_refuses(self):
        fake = FakeGitHub()
        for body in (b"not json", b"[1]"):
            fake.routes[f"{ASSETS}/2?sig"] = (200, {}, body)
            with self.assertRaises(DeployError):
                self.releases(fake).fetch("2.15.0")

    def test_no_token_is_unavailable(self):
        fake = FakeGitHub()
        releases = github.GitHubReleases(
            transport=fake, repo="demo/sentinel", cache_dir=self.cache, env={},
            run=mock.Mock(side_effect=FileNotFoundError("gh")))
        with self.assertRaises(github.ReleaseUnavailable) as caught:
            releases.fetch("2.15.0")
        self.assertIn("no GitHub token", str(caught.exception))
        self.assertEqual(fake.calls, [])


class TokenTests(unittest.TestCase):
    def test_env_first_then_gh(self):
        run = mock.Mock()
        self.assertEqual(github.github_token({"GITHUB_TOKEN": " a "}, run), "a")
        self.assertEqual(github.github_token({"GH_TOKEN": "b"}, run), "b")
        run.assert_not_called()
        run.return_value = subprocess.CompletedProcess([], 0, "c\n", "")
        self.assertEqual(github.github_token({}, run), "c")
        self.assertEqual(run.call_args.args[0], ["gh", "auth", "token"])
        self.assertIn("timeout", run.call_args.kwargs)

    def test_gh_failing_or_timing_out_gives_none(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 1, "", "not logged in"))
        self.assertIsNone(github.github_token({}, run))
        run = mock.Mock(side_effect=subprocess.TimeoutExpired("gh", 10))
        self.assertIsNone(github.github_token({}, run))


class FindPackageTests(unittest.TestCase):
    """DeployClient.prepare's choice of package, and what it reports."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.tmp = Path(tmp)
        self.laptop_zip = self.tmp / "dist" / github.ZIP_NAME
        self.laptop_zip.parent.mkdir()
        self.laptop_zip.write_bytes(package_zip(version="2.15.0",
                                                commit="aaa1111"))
        p = mock.patch.object(client_mod, "DEFAULT_PACKAGE", self.laptop_zip)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(client_mod, "REPO_CONFIG",
                              self.tmp / "absent.json")
        p.start()
        self.addCleanup(p.stop)

    def client(self, fake):
        deploy = DeployClient("http://sentinel", "d" * 40, releases=(
            github.GitHubReleases(transport=fake, repo="demo/sentinel", token="t",
                                  cache_dir=self.tmp / "github")))
        deploy.request = mock.Mock(return_value={"flags": [], "token": "x"})
        return deploy

    def test_github_first(self):
        result = self.client(FakeGitHub()).prepare(version="2.15.0")
        self.assertEqual(result["package"]["source"], "github")
        self.assertEqual(result["package"]["commit"], "bbb2222")
        self.assertNotIn("fallback_reason", result["package"])

    def test_a_missing_release_falls_back_to_the_laptop_dist(self):
        result = self.client(FakeGitHub(version="2.14.0")).prepare(
            version="2.15.0")
        self.assertEqual(result["package"]["source"], "laptop dist")
        self.assertEqual(result["package"]["commit"], "aaa1111")
        self.assertIn("no GitHub release v2.15.0",
                      result["package"]["fallback_reason"])

    def test_a_network_error_falls_back_to_the_laptop_dist(self):
        fake = FakeGitHub()
        fake.routes[f"{API}/releases/tags/v2.15.0"] = URLError("timed out")
        result = self.client(fake).prepare(version="2.15.0")
        self.assertEqual(result["package"]["source"], "laptop dist")
        self.assertIn("timed out", result["package"]["fallback_reason"])

    def test_a_release_that_fails_verification_does_not_fall_back(self):
        deploy = self.client(FakeGitHub(dirty=True))
        with self.assertRaises(DeployError):
            deploy.prepare(version="2.15.0")
        deploy.request.assert_not_called()

    def test_an_explicit_package_path_is_the_laptop_file(self):
        fake = FakeGitHub()
        result = self.client(fake).prepare(version="2.15.0",
                                           package_path=self.laptop_zip)
        self.assertEqual(result["package"]["source"], "laptop dist")
        self.assertEqual(fake.calls, [])

    def test_a_fallback_with_no_laptop_package_names_both(self):
        self.laptop_zip.unlink()
        with self.assertRaises(DeployError) as caught:
            self.client(FakeGitHub(version="2.14.0")).prepare(
                version="2.15.0")
        self.assertIn("GitHub: no GitHub release", str(caught.exception))
        self.assertIn("Laptop dist/", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
