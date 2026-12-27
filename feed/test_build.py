"""Tests for build.py. They need dpkg-dev, apt, gpg, rpm and createrepo-c.

A small web server plays GitHub and the published feed, so nothing here
touches the network.
"""

import functools
import gzip
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import build

FEED = Path(__file__).resolve().parent


def run(*command, **options):
    return subprocess.run(command, check=True, capture_output=True, text=True, **options).stdout


def make_deb(directory, name, version="1.0-1", arch="amd64", file=None):
    root = Path(tempfile.mkdtemp(dir=directory))
    (root / "DEBIAN").mkdir()
    (root / "DEBIAN/control").write_text(
        f"Package: {name}\nVersion: {version}\nArchitecture: {arch}\n"
        f"Maintainer: Nobody <nobody@example.invalid>\nDescription: Test <{name}>\n"
    )
    target = Path(directory) / (file or f"{name}_{version}_{arch}.deb")
    run("dpkg-deb", "--root-owner-group", "--build", str(root), str(target))
    shutil.rmtree(root)
    return target


def make_rpm(directory, name, version="1.0", arch="x86_64"):
    top = Path(tempfile.mkdtemp(dir=directory))
    spec = top / "test.spec"
    spec.write_text(
        f"Name: {name}\nVersion: {version}\nRelease: 1\nSummary: Test\nLicense: MIT\n"
        "%description\nTest\n%files\n"
    )
    run("rpmbuild", "-bb", "--target", arch, "--define", f"_topdir {top}", str(spec))
    built = next(top.glob("RPMS/*/*.rpm"))
    target = Path(directory) / built.name
    shutil.move(built, target)
    shutil.rmtree(top)
    return target


class Server(http.server.ThreadingHTTPServer):
    """Serves `self.pages` (path to bytes) first, then files below `self.root`."""

    def __init__(self, root):
        self.pages = {}
        self.seen = []
        handler = functools.partial(Handler, directory=str(root))
        super().__init__(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        page = self.server.pages.get(self.path)
        if page is None:
            return super().do_GET()
        if isinstance(page, int):
            return self.send_error(page)
        if isinstance(page, str):
            self.send_response(301)
            self.send_header("Location", page)
            return self.end_headers()
        self.send_response(200)
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, *_):
        pass


class FeedTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.www = self.tmp / "www"
        self.repo = self.tmp / "repo"
        (self.repo / "debs").mkdir(parents=True)
        self.www.mkdir()
        self.server = Server(self.www)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.out = self.www / "packages"
        environment = {
            "GITHUB_API_URL": f"{self.server.url}/api",
            "GITHUB_SERVER_URL": self.server.url,
            "GITHUB_REPOSITORY": "apexsur/packages",
            "GITHUB_OUTPUT": str(self.tmp / "output"),
            "FEED_URL": f"{self.server.url}/packages",
            "GH_TOKEN": "secret-token",
            "no_proxy": "127.0.0.1",
            "APT_GPG_PRIVATE_KEY": "",
        }
        for patch in (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(build, "ROOT", self.repo),
            mock.patch.object(build, "RETRY_SECONDS", 0),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        make_deb(self.repo / "debs", "local.app", arch="iphoneos-arm")
        self.sources('repo = "apexsur/term"\nid = 7\npackages = ["new", "old"]\nformats = ["deb", "rpm"]')

    def sources(self, *tables):
        text = "\n".join(f"[[source]]\n{table}\n" for table in tables)
        (self.repo / "sources.toml").write_text(text)

    def release(self, *files, repo="apexsur/term", number=7, name=None, digest=None):
        """Publishes a release of `repo` on the fake GitHub."""
        name = name or repo
        assets = []
        for file in files:
            data = file.read_bytes()
            path = f"/{name}/releases/download/v1/{file.name}"
            self.server.pages[path] = data
            real = "sha256:" + hashlib.sha256(data).hexdigest()
            assets.append(
                {
                    "name": file.name,
                    "browser_download_url": self.server.url + path,
                    "digest": real if digest is None else digest,
                }
            )
        about = {"id": number, "full_name": name}
        self.server.pages[f"/api/repos/{name}"] = json.dumps(about).encode()
        self.server.pages[f"/api/repos/{name}/releases/latest"] = json.dumps({"assets": assets}).encode()

    def term_files(self, name="old", version="1.0"):
        files = [make_deb(self.tmp, name, f"{version}-1", arch) for arch in ("amd64", "arm64", "armhf")]
        return [*files, make_rpm(self.tmp, name, version)]

    def build(self, *arguments):
        """Builds next to the live feed, then puts it live, as Pages does."""
        (self.tmp / "output").write_text("")
        fresh = self.tmp / "fresh"
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            build.main(["--out", str(fresh), *arguments])
        shutil.rmtree(self.out, ignore_errors=True)
        shutil.move(fresh, self.out)
        lines = (self.tmp / "output").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)

    def published(self):
        packages = json.loads((self.out / "feed.json").read_text())["packages"]
        return sorted((p["format"], p["name"], p["version"], p["arch"]) for p in packages)

    def key(self):
        """A throwaway signing key: (secret, public)."""
        home = Path(tempfile.mkdtemp(dir=self.tmp))
        home.chmod(0o700)
        gpg = ("gpg", "--homedir", str(home), "--batch", "--quiet")
        run(*gpg, "--passphrase", "", "--quick-generate-key", "Test <test@example.invalid>", "rsa2048", "sign", "1y")
        pair = run(*gpg, "--armor", "--export-secret-keys"), run(*gpg, "--armor", "--export")
        run("gpgconf", "--homedir", str(home), "--kill", "all")
        return pair

    def apt(self, *arguments, options="trusted=yes", arch="amd64"):
        """Runs apt-get against the live feed, with a system of its own."""
        root = self.tmp / "apt"
        for path in ("state/lists/partial", "cache/archives/partial", "etc/apt.conf.d", "etc/preferences.d"):
            (root / path).mkdir(parents=True, exist_ok=True)
        (root / "status").touch()
        (root / "sources.list").write_text(f"deb [{options}] {self.server.url}/packages/ ./\n")
        settings = {
            "Dir::State": root / "state",
            "Dir::State::status": root / "status",
            "Dir::Cache": root / "cache",
            "Dir::Etc": root / "etc",
            "Dir::Etc::sourcelist": root / "sources.list",
            "Dir::Etc::sourceparts": "/dev/null",
            "APT::Architecture": arch,
            "APT::Architectures": arch,
            "APT::Sandbox::User": "",
            "APT::Update::Error-Mode": "any",
            "Acquire::http::Proxy": "DIRECT",
        }
        flags = [flag for key, value in settings.items() for flag in ("-o", f"{key}={value}")]
        return subprocess.run(["apt-get", *flags, *arguments], cwd=root, capture_output=True, text=True)


class Sources(FeedTest):
    def test_publishes_every_architecture_and_format(self):
        self.release(*self.term_files())
        self.build()
        self.assertEqual(
            self.published(),
            [
                ("deb", "local.app", "1.0-1", "iphoneos-arm"),
                ("deb", "old", "1.0-1", "amd64"),
                ("deb", "old", "1.0-1", "arm64"),
                ("deb", "old", "1.0-1", "armhf"),
                ("rpm", "old", "1.0-1", "x86_64"),
            ],
        )

    def test_takes_the_new_name_as_soon_as_a_release_has_it(self):
        self.release(*self.term_files("new"), make_deb(self.tmp, "old", "1.0-1", "all"))
        self.build()
        names = {(name, arch) for _, name, _, arch in self.published() if name != "local.app"}
        self.assertEqual(
            names, {("new", "amd64"), ("new", "arm64"), ("new", "armhf"), ("new", "x86_64"), ("old", "all")}
        )

    def test_ignores_files_that_are_not_ours_to_publish(self):
        other = make_deb(self.tmp, "other")
        source = self.tmp / "old-1.0-1.src.rpm"
        source.write_bytes(b"not for users")
        self.release(*self.term_files(), other, source)
        self.build()
        self.assertEqual({name for _, name, _, _ in self.published()}, {"local.app", "old"})

    def test_follows_a_renamed_repository(self):
        self.release(*self.term_files(), name="somebody/else")
        self.server.pages["/api/repos/apexsur/term"] = f"{self.server.url}/api/repos/somebody/else"
        self.build()
        self.assertIn(("rpm", "old", "1.0-1", "x86_64"), self.published())

    def test_rejects_another_repository_under_the_same_name(self):
        self.release(*self.term_files(), number=8)
        with self.assertRaisesRegex(SystemExit, "not the repository"):
            self.build()

    def test_the_token_goes_to_the_api_alone(self):
        self.release(*self.term_files())
        self.build()
        sent = {path.startswith("/api/") for path, token in self.server.seen if token}
        self.assertEqual(sent, {True})

    def test_a_pinned_tag_is_used(self):
        self.sources('repo = "apexsur/term"\nid = 7\ntag = "v0"\npackages = ["old"]\nformats = ["deb"]')
        self.release(make_deb(self.tmp, "old"))
        latest = self.server.pages.pop("/api/repos/apexsur/term/releases/latest")
        self.server.pages["/api/repos/apexsur/term/releases/tags/v0"] = latest
        self.build()
        self.assertIn(("deb", "old", "1.0-1", "amd64"), self.published())

    def test_an_unknown_setting_is_an_error(self):
        self.sources('repo = "apexsur/term"\nid = 7\npackages = ["old"]\nformats = ["deb"]\noptoinal = true')
        with self.assertRaisesRegex(SystemExit, "optoinal"):
            self.build()


class Failures(FeedTest):
    def setUp(self):
        super().setUp()
        self.release(*self.term_files())
        self.build()
        self.before = self.published()

    def assert_kept(self, reason):
        outputs = self.build()
        self.assertEqual(self.published(), self.before)
        self.assertRegex(outputs["problems"], reason)

    def test_an_unreachable_source_keeps_all_of_its_packages(self):
        self.server.pages["/api/repos/apexsur/term"] = 500
        self.assert_kept("500")

    def test_a_wrong_checksum_keeps_the_last_good_version(self):
        self.release(*self.term_files(version="2.0"), digest="sha256:" + "0" * 64)
        self.assert_kept("checksum")

    def test_a_missing_checksum_keeps_the_last_good_version(self):
        self.release(*self.term_files(version="2.0"), digest="")
        self.assert_kept("checksum")

    def test_a_release_without_rpm_is_a_problem(self):
        self.release(*self.term_files(version="2.0")[:3])
        self.assert_kept("no rpm")

    def test_a_file_that_lies_about_its_package_is_a_problem(self):
        fake = make_deb(self.tmp, "evil", file="old_2.0-1_amd64.deb")
        self.release(fake, make_rpm(self.tmp, "old", "2.0"))
        self.assert_kept("evil")

    def test_a_download_from_elsewhere_is_a_problem(self):
        release = json.loads(self.server.pages["/api/repos/apexsur/term/releases/latest"])
        asset = release["assets"][0]
        path = asset["browser_download_url"].removeprefix(self.server.url)
        self.server.pages[f"/elsewhere{path}"] = self.server.pages[path]
        asset["browser_download_url"] = f"{self.server.url}/elsewhere{path}"
        self.server.pages["/api/repos/apexsur/term/releases/latest"] = json.dumps(release).encode()
        self.assert_kept("unexpected address")

    def test_a_damaged_live_copy_is_not_kept(self):
        self.server.pages["/api/repos/apexsur/term"] = 404
        (self.out / "debs/old_1.0-1_arm64.deb").write_bytes(b"damaged")
        with self.assertRaisesRegex(SystemExit, "nothing was published"):
            self.build()

    def test_nothing_is_published_without_a_copy_to_keep(self):
        shutil.rmtree(self.out)
        self.server.pages["/api/repos/apexsur/term"] = 404
        with self.assertRaisesRegex(SystemExit, "nothing was published"):
            self.build()

    def test_an_optional_source_may_be_missing(self):
        table = 'repo = "apexsur/term"\nid = 7\npackages = ["old"]\nformats = ["deb"]\noptional = true'
        self.sources(table)
        shutil.rmtree(self.out)
        self.server.pages["/api/repos/apexsur/term"] = 404
        outputs = self.build()
        self.assertEqual(outputs["problems"], "")
        self.assertEqual({name for _, name, _, _ in self.published()}, {"local.app"})


class Local(FeedTest):
    def setUp(self):
        super().setUp()
        self.sources()

    def test_only_the_newest_version_is_published(self):
        for version in ("1.0-10", "1.0-9"):
            make_deb(self.repo / "debs", "local.app", version, "iphoneos-arm")
        self.build()
        self.assertEqual(self.published(), [("deb", "local.app", "1.0-10", "iphoneos-arm")])
        self.assertEqual([f.name for f in (self.out / "debs").iterdir()], ["local.app_1.0-10_iphoneos-arm.deb"])

    def test_a_wrong_file_name_is_an_error(self):
        make_deb(self.repo / "debs", "local.app", "2.0", file="app.deb")
        with self.assertRaisesRegex(SystemExit, "local.app_2.0_amd64.deb"):
            self.build()

    def test_an_unreadable_package_is_an_error(self):
        (self.repo / "debs/broken_1_amd64.deb").write_bytes(b"broken")
        with self.assertRaisesRegex(SystemExit, "broken_1_amd64.deb"):
            self.build()


class Changes(FeedTest):
    def setUp(self):
        super().setUp()
        self.release(*self.term_files())

    def test_the_first_build_is_a_change(self):
        self.assertEqual(self.build()["changed"], "true")

    def test_the_same_packages_are_not(self):
        self.build()
        self.assertEqual(self.build()["changed"], "false")

    def test_a_new_release_is(self):
        self.build()
        self.release(*self.term_files(version="1.1"))
        self.assertEqual(self.build()["changed"], "true")

    def test_a_new_key_is(self):
        self.build()
        with mock.patch.dict(os.environ, APT_GPG_PRIVATE_KEY=self.key()[0]):
            self.assertEqual(self.build()["changed"], "true")


class Clients(FeedTest):
    def setUp(self):
        super().setUp()
        self.release(*self.term_files())

    def repomd(self):
        return (self.out / "rpm/repodata/repomd.xml").read_text()

    def test_apt_installs_from_an_unsigned_feed(self):
        self.build()
        update = self.apt("update")
        self.assertEqual(update.returncode, 0, update.stderr)
        for arch in ("amd64", "arm64", "armhf"):
            self.apt("update", arch=arch)
            download = self.apt("download", "old", arch=arch)
            self.assertEqual(download.returncode, 0, download.stderr)
            self.assertTrue((self.tmp / f"apt/old_1.0-1_{arch}.deb").exists())

    def test_apt_accepts_our_signature_and_no_other(self):
        secret, public = self.key()
        (self.repo / "signing-key.asc").write_text(public)
        with mock.patch.dict(os.environ, APT_GPG_PRIVATE_KEY=secret):
            self.build()
        ours = f"signed-by={self.out}/apexsur.asc"
        # New APT reads InRelease, and old APT Release with Release.gpg.
        for unused in ("InRelease", "Release.gpg"):
            with self.subTest(without=unused):
                shutil.move(self.out / unused, self.tmp / unused)
                shutil.rmtree(self.tmp / "apt", ignore_errors=True)
                update = self.apt("update", options=ours)
                self.assertEqual(update.returncode, 0, update.stderr)
                shutil.move(self.tmp / unused, self.out / unused)
        other = self.tmp / "other.asc"
        other.write_text(self.key()[1])
        shutil.rmtree(self.tmp / "apt")
        self.assertNotEqual(self.apt("update", options=f"signed-by={other}").returncode, 0)

    def test_the_rpm_index_lists_the_packages(self):
        self.build()
        primary = re.search(r'href="(repodata/[^"]*primary\.xml[^"]*)"', self.repomd())[1]
        data = (self.out / "rpm" / primary).read_bytes()
        if primary.endswith(".gz"):
            text = gzip.decompress(data).decode()
        else:
            text = subprocess.run(["zstd", "-dc"], input=data, check=True, capture_output=True).stdout.decode()
        self.assertIn("packages/old-1.0-1.x86_64.rpm", text)

    def test_the_rpm_index_is_signed_with_the_same_key(self):
        secret, public = self.key()
        (self.repo / "signing-key.asc").write_text(public)
        with mock.patch.dict(os.environ, APT_GPG_PRIVATE_KEY=secret):
            self.build()
        ring = self.tmp / "ring.gpg"
        run("gpg", "--batch", "--yes", "--dearmor", "-o", str(ring), str(self.out / "apexsur.asc"))
        repodata = self.out / "rpm/repodata"
        run("gpgv", "--keyring", str(ring), str(repodata / "repomd.xml.asc"), str(repodata / "repomd.xml"))
        settings = (self.out / "rpm/apexsur.repo").read_text()
        self.assertIn("repo_gpgcheck=1", settings)
        self.assertIn(f"gpgkey={self.server.url}/packages/apexsur.asc", settings)

    def test_an_unsigned_rpm_feed_says_so(self):
        self.build()
        settings = (self.out / "rpm/apexsur.repo").read_text()
        self.assertIn("repo_gpgcheck=0", settings)
        self.assertNotIn("gpgkey", settings)
        self.assertIn(f"baseurl={self.server.url}/packages/rpm/", settings)


class Signing(FeedTest):
    def setUp(self):
        super().setUp()
        self.sources()
        self.secret, self.public = self.key()

    def test_a_signed_feed_never_becomes_unsigned(self):
        (self.repo / "signing-key.asc").write_text(self.public)
        with self.assertRaisesRegex(SystemExit, "APT_GPG_PRIVATE_KEY"):
            self.build()

    def test_another_key_is_refused(self):
        (self.repo / "signing-key.asc").write_text(self.key()[1])
        with mock.patch.dict(os.environ, APT_GPG_PRIVATE_KEY=self.secret):
            with self.assertRaisesRegex(SystemExit, "signing-key.asc"):
                self.build()

    def test_a_preview_needs_no_key(self):
        (self.repo / "signing-key.asc").write_text(self.public)
        self.build("--preview")
        self.assertFalse((self.out / "InRelease").exists())

    def test_the_secret_key_is_not_published(self):
        with mock.patch.dict(os.environ, APT_GPG_PRIVATE_KEY=self.secret):
            self.build()
        for file in self.out.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"PRIVATE KEY", file.read_bytes(), file)


class Page(FeedTest):
    def setUp(self):
        super().setUp()
        self.release(*self.term_files())

    def page(self):
        return (self.out / "index.html").read_text()

    def test_one_row_per_package_with_all_downloads(self):
        self.build()
        self.assertEqual(self.page().count("<code>old</code>"), 1)
        for file in ("debs/old_1.0-1_armhf.deb", "rpm/packages/old-1.0-1.x86_64.rpm"):
            self.assertIn(f'href="{file}"', self.page())
        self.assertNotRegex(self.page(), r"\{\{\w+\}\}")

    def test_descriptions_are_escaped(self):
        self.build()
        self.assertIn("Test &lt;old&gt;", self.page())

    def test_the_address_follows_the_repository(self):
        del os.environ["FEED_URL"]
        with mock.patch.dict(os.environ, GITHUB_REPOSITORY="NewName/things"):
            self.assertEqual(build.feed_url(), "https://newname.github.io/things")

    def test_the_instructions_match_the_signature(self):
        self.build()
        self.assertIn("trusted=yes", self.page())
        with mock.patch.dict(os.environ, APT_GPG_PRIVATE_KEY=self.key()[0]):
            self.build()
        self.assertNotIn("trusted=yes", self.page())
        self.assertIn("signed-by=/etc/apt/keyrings/apexsur.asc", self.page())

    def test_the_example_is_a_package_of_the_feed(self):
        self.build()
        self.assertIn("sudo apt install old", self.page())
        self.assertIn("sudo dnf install old", self.page())


class Repository(unittest.TestCase):
    """The real sources.toml and debs/, rather than made up ones."""

    def test_the_sources_are_valid_and_pinned(self):
        for source in build.load_sources():
            self.assertTrue(source.id or source.optional, source.repo)

    def test_the_packages_in_the_repository_are_valid(self):
        self.assertTrue(build.local_packages())


if __name__ == "__main__":
    unittest.main()
