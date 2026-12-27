#!/usr/bin/env python3
"""Builds the APT and RPM feed that GitHub Pages serves.

The packages come from debs/ and from the GitHub releases in sources.toml. A
source that fails keeps the packages it has in the live feed; if it has none,
nothing is published at all, so the live feed stays as it is.

Needs dpkg-dev, rpm and createrepo-c, and gpg to sign.
"""

import argparse
import bz2
import dataclasses
import gzip
import hashlib
import html
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RETRY_SECONDS = 3

# name_version_arch.deb and name-version-release.arch.rpm
FILES = {
    "deb": re.compile(r"(?P<name>[a-z0-9][a-z0-9+.-]*)_[0-9A-Za-z.+~-]+_[a-z0-9-]+\.deb"),
    "rpm": re.compile(r"(?P<name>[A-Za-z0-9][A-Za-z0-9+._-]*)-[0-9A-Za-z.+~^]+-[0-9A-Za-z.+~^]+\.(?!src\.)\w+\.rpm"),
}
DIRECTORY = {"deb": "debs", "rpm": "rpm/packages"}


class SourceError(Exception):
    """A source can't be used now. The others still can."""


@dataclasses.dataclass(frozen=True)
class Source:
    repo: str
    packages: list
    formats: list
    id: int | None = None  # GitHub's number, which stays when the name changes
    tag: str | None = None  # instead of the latest release
    optional: bool = False  # may be missing from the feed

    @property
    def key(self):
        return str(self.id or self.repo)


@dataclasses.dataclass(frozen=True)
class Package:
    format: str
    name: str
    version: str
    arch: str
    file: str
    sha256: str
    source: str  # the key of its Source, or "debs"


def annotate(level, text):
    print(f"::{level}::{text}" if os.environ.get("GITHUB_ACTIONS") else f"{level}: {text}", file=sys.stderr)


def run(*command, **options):
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True, **options).stdout


def feed_url():
    """Where Pages serves this repository, unless FEED_URL says otherwise."""
    owner, name = os.environ.get("GITHUB_REPOSITORY", "apexsur/packages").split("/")
    return (os.environ.get("FEED_URL") or f"https://{owner.lower()}.github.io/{name}").rstrip("/")


def fetch(url, token=None):
    request = urllib.request.Request(url, headers={"User-Agent": "package-feed"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            problem = SourceError(f"{url}: HTTP {error.code}")
            error.close()
            if error.code < 500 and error.code != 429:
                break
        except OSError as error:
            problem = SourceError(f"{url}: {error}")
        if attempt < 2:
            time.sleep(RETRY_SECONDS * (attempt + 1))
    raise problem


def api(path):
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    return json.loads(fetch(f"{base}/{path}", os.environ.get("GH_TOKEN")))


def load_sources():
    tables = tomllib.loads((ROOT / "sources.toml").read_text()).get("source", [])
    try:
        sources = [Source(**table) for table in tables]
    except TypeError as error:
        sys.exit(f"sources.toml: {error}")
    for source in sources:
        if unknown := set(source.formats) - set(FILES):
            sys.exit(f"sources.toml: {source.repo}: unknown format {', '.join(unknown)}")
    return sources


def inspect(path, kind, source):
    """Describes a package by what is inside it, not by its file name."""
    try:
        if kind == "deb":
            fields = [run("dpkg-deb", "-f", path, field).strip() for field in ("Package", "Version", "Architecture")]
        else:
            fields = run("rpm", "-qp", "--nosignature", "--qf", "%{NAME}\n%{VERSION}-%{RELEASE}\n%{ARCH}", path).split("\n")
    except subprocess.CalledProcessError:
        raise SourceError(f"{path.name}: not a readable {kind} package") from None
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return Package(kind, *fields, f"{DIRECTORY[kind]}/{path.name}", digest, source)


def local_packages():
    packages = []
    for path in sorted((ROOT / "debs").glob("*.deb")):
        try:
            package = inspect(path, "deb", "debs")
        except SourceError as error:
            sys.exit(f"debs/{error}")
        version = package.version.split(":")[-1]
        expected = f"{package.name}_{version}_{package.arch}.deb"
        if path.name != expected:
            sys.exit(f"debs/{path.name}: must be called {expected}")
        packages.append(package)
    return packages


def fetch_release(source, out):
    """Downloads the packages of a source's release, and checks each of them."""
    repo = api(f"repos/{source.repo}")
    if source.id and repo["id"] != source.id:
        raise SourceError(f"{source.repo} is not the repository it was: its id is {repo['id']}, not {source.id}")
    name = repo["full_name"]
    release = api(f"repos/{name}/releases/" + (f"tags/{source.tag}" if source.tag else "latest"))
    downloads = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{name}/releases/download/"
    packages = []
    for kind in source.formats:
        found = False
        for asset in release["assets"]:
            match = FILES[kind].fullmatch(asset["name"])
            if not match or match["name"] not in source.packages:
                continue
            found = True
            url, digest = asset["browser_download_url"], asset.get("digest")
            if not url.startswith(downloads):
                raise SourceError(f"{asset['name']}: unexpected address {url}")
            data = fetch(url)
            if digest != "sha256:" + hashlib.sha256(data).hexdigest():
                raise SourceError(f"{asset['name']}: the checksum is not the one GitHub gives ({digest or 'none'})")
            path = out / DIRECTORY[kind] / asset["name"]
            path.write_bytes(data)
            package = inspect(path, kind, source.key)
            if package.name != match["name"]:
                raise SourceError(f"{asset['name']}: contains the package {package.name}")
            packages.append(package)
        if not found:
            raise SourceError(f"{name}: the release has no {kind} of {' or '.join(source.packages)}")
    return packages


def live_feed():
    """What the last published feed says it holds."""
    try:
        return json.loads(fetch(f"{feed_url()}/feed.json"))
    except (SourceError, ValueError) as error:
        annotate("notice", f"No live feed to compare with: {error}")
        return {"packages": [], "key": None}


def keep_live(source, live, out):
    """Copies the packages of a source from the live feed."""
    packages = [Package(**entry) for entry in live["packages"] if entry["source"] == source.key]
    for package in packages:
        kind, name = package.format, Path(package.file).name
        if package.file != f"{DIRECTORY[kind]}/{name}" or not FILES[kind].fullmatch(name):
            raise SourceError(f"{package.file}: unexpected path in the live feed")
        data = fetch(f"{feed_url()}/{quote(package.file)}")
        if hashlib.sha256(data).hexdigest() != package.sha256:
            raise SourceError(f"{package.file}: the live copy is damaged")
        (out / package.file).write_bytes(data)
    return packages


def collect(out, live):
    """Fills `out` with packages. Returns them and what went wrong."""
    packages, problems = local_packages(), []
    for package in packages:
        shutil.copy(ROOT / package.file, out / package.file)
    for source in load_sources():
        # A directory of its own, so that a failed source leaves nothing behind.
        with tempfile.TemporaryDirectory(dir=out.parent) as temporary:
            fresh = Path(temporary)
            for directory in DIRECTORY.values():
                (fresh / directory).mkdir(parents=True)
            try:
                found = fetch_release(source, fresh)
            except (SourceError, KeyError, ValueError) as error:
                try:
                    found = keep_live(source, live, fresh)
                except SourceError as damage:
                    found, error = [], f"{error}; {damage}"
                if not found and not source.optional:
                    sys.exit(f"{source.repo}: {error}. There is no live copy to keep, so nothing was published.")
                if source.optional:
                    annotate("warning", f"{source.repo}, which is optional: {error}")
                else:
                    annotate("error", f"{source.repo}: {error}. Its live packages stay.")
                    problems.append(f"{source.repo}: {error}")
            for package in found:
                shutil.move(fresh / package.file, out / package.file)
            packages += found
    return newest(packages, out), problems


def newest(packages, out):
    """Keeps one version of each package and architecture, and deletes the rest."""
    best = {}
    for package in packages:
        slot = package.format, package.name, package.arch
        other = best.get(slot)
        if other is None:
            best[slot] = package
            continue
        if package.format == "rpm":
            sys.exit(f"{package.file} and {other.file} are the same package")
        newer = subprocess.run(["dpkg", "--compare-versions", package.version, "gt", other.version]).returncode == 0
        best[slot], old = (package, other) if newer else (other, package)
        if old.file != best[slot].file:
            (out / old.file).unlink()
    return sorted(best.values(), key=lambda p: (p.name.lower(), p.format, p.arch))


def write_apt_index(out):
    index = run("dpkg-scanpackages", "--multiversion", "debs", "/dev/null", cwd=out, stderr=subprocess.DEVNULL).encode()
    files = {
        "Packages": index,
        "Packages.gz": gzip.compress(index, mtime=0),
        "Packages.bz2": bz2.compress(index),
        "Packages.xz": lzma.compress(index),
    }
    archs = sorted(set(re.findall(r"^Architecture: (.+)$", index.decode(), re.M)))
    lines = [
        "Origin: apexsur",
        "Label: apexsur",
        "Suite: stable",
        "Codename: stable",
        f"Architectures: {' '.join(archs)}",
        "Components: main",
        "Description: Packages by apexsur",
        f"Date: {formatdate(usegmt=True)}",
    ]
    # MD5Sum is for the old APT on jailbroken devices.
    for title, algorithm in (("MD5Sum", "md5"), ("SHA1", "sha1"), ("SHA256", "sha256")):
        lines.append(f"{title}:")
        lines += [f" {hashlib.new(algorithm, data).hexdigest()} {len(data)} {name}" for name, data in files.items()]
    for name, data in files.items():
        (out / name).write_bytes(data)
    (out / "Release").write_text("\n".join(lines) + "\n")
    return index.decode()


def write_rpm_index(out, signed):
    run("createrepo_c", "--quiet", out / "rpm")
    settings = [
        "[apexsur]",
        "name=apexsur",
        f"baseurl={feed_url()}/rpm/",
        "enabled=1",
        # The index is signed and holds each package's checksum.
        "gpgcheck=0",
        f"repo_gpgcheck={int(signed)}",
    ]
    if signed:
        settings.append(f"gpgkey={feed_url()}/apexsur.asc")
    (out / "rpm/apexsur.repo").write_text("\n".join(settings) + "\n")


class Signer:
    """The signing key, in a keyring that is gone afterwards."""

    def __init__(self, secret):
        self.home = tempfile.mkdtemp()  # private to this user
        self.gpg("--import", input=secret)
        self.fingerprint = self.fingerprints("--list-secret-keys")[0]

    def gpg(self, *arguments, **options):
        return run("gpg", "--homedir", self.home, "--batch", "--yes", "--quiet", *arguments, **options)

    def fingerprints(self, *arguments):
        return re.findall(r"^fpr:+([0-9A-F]+):", self.gpg("--with-colons", *arguments), re.M)

    def sign(self, out):
        self.gpg("--clearsign", "-o", out / "InRelease", out / "Release")
        for file in ("Release", "rpm/repodata/repomd.xml"):
            target = out / ("Release.gpg" if file == "Release" else f"{file}.asc")
            self.gpg("--armor", "--detach-sign", "-o", target, out / file)
        (out / "apexsur.asc").write_text(self.gpg("--armor", "--export", self.fingerprint))

    def close(self):
        subprocess.run(["gpgconf", "--homedir", self.home, "--kill", "all"], check=False)
        shutil.rmtree(self.home, ignore_errors=True)


def open_signer(preview):
    """The key to sign with, or None. A feed that was signed has to stay so."""
    committed, secret = ROOT / "signing-key.asc", os.environ.get("APT_GPG_PRIVATE_KEY")
    if preview:
        return None
    if not secret:
        if committed.exists():
            sys.exit("signing-key.asc is there, but the secret APT_GPG_PRIVATE_KEY is not. Nothing was published.")
        annotate("warning", "The feed is not signed. feed/setup-signing.sh changes that.")
        return None
    signer = Signer(secret)
    if committed.exists():
        if signer.fingerprint not in signer.fingerprints("--show-keys", str(committed)):
            signer.close()
            sys.exit("APT_GPG_PRIVATE_KEY is not the key in signing-key.asc. Nothing was published.")
    else:
        annotate("warning", "Commit the public key as signing-key.asc, so that the feed can't become unsigned.")
    return signer


def parse_descriptions(index):
    """Name and first line of the description of every package in an APT index."""
    found = {}
    for block in index.strip().split("\n\n"):
        fields = dict(re.findall(r"^([\w-]+): (.*)$", block, re.M))
        found[fields["Package"]] = fields.get("Name", fields["Package"]), fields.get("Description", "")
    return found


def write_page(out, packages, index, signed):
    url, e = feed_url() + "/", html.escape
    keyring = "/etc/apt/keyrings/apexsur.asc"
    if signed:
        setup = (
            f"sudo install -d -m 0755 /etc/apt/keyrings\n"
            f"sudo curl -fsSL {url}apexsur.asc -o {keyring}\n"
            f"echo 'deb [signed-by={keyring}] {url} ./' | sudo tee /etc/apt/sources.list.d/apexsur.list\n"
        )
        trust = "The feed is signed, and your system checks every update against that key."
    else:
        setup = f"echo 'deb [trusted=yes] {url} ./' | sudo tee /etc/apt/sources.list.d/apexsur.list\n"
        trust = (
            "The feed is <strong>not signed yet</strong>. <code>trusted=yes</code> makes APT skip that check, "
            "so use it only if you trust apexsur and GitHub."
        )

    def example(kind):
        ours = {p.name for p in packages if p.format == kind and p.source != "debs"}
        return next((name for source in load_sources() for name in source.packages if name in ours), "PACKAGE")

    descriptions, rows = parse_descriptions(index), []
    for name in dict.fromkeys(package.name for package in packages):
        files = [package for package in packages if package.name == name]
        title, description = descriptions.get(name, (name, ""))
        versions = " / ".join(dict.fromkeys(package.version for package in files))
        links = " ".join(f'<a href="{e(quote(p.file))}">{e(p.arch)} .{p.format}</a>' for p in files)
        label = f"<code>{e(name)}</code>" if title == name else f"{e(title)} <code>{e(name)}</code>"
        rows.append(
            f'<li><h3>{label} <span class="version">{e(versions)}</span></h3>'
            f'<p>{e(description)}</p><p class="files">{links}</p></li>'
        )

    values = {
        "URL": e(url),
        "CYDIA_LINK": e(f"cydia://url/https://cydia.saurik.com/api/share#?source={quote(url, safe='')}"),
        "SILEO_LINK": e(f"sileo://source/{url}"),
        "ZEBRA_LINK": e(f"zebra://sources/add/{url}"),
        "APT_SETUP": e(f"{setup}sudo apt update\nsudo apt install {example('deb')}"),
        "DNF_SETUP": e(
            f"sudo curl -fsSL {url}rpm/apexsur.repo -o /etc/yum.repos.d/apexsur.repo\nsudo dnf install {example('rpm')}"
        ),
        "TRUST": trust,
        "PACKAGES": "\n".join(rows),
    }
    template = (HERE / "index.template.html").read_text()
    (out / "index.html").write_text(re.sub(r"\{\{(\w+)\}\}", lambda match: values[match[1]], template))


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", type=Path, default=ROOT / "_site", help="where to write it (default: _site)")
    parser.add_argument("--preview", action="store_true", help="build without signing, also when there is a key")
    options = parser.parse_args(arguments)
    out = options.out.resolve()

    signer = open_signer(options.preview)
    try:
        shutil.rmtree(out, ignore_errors=True)
        for directory in DIRECTORY.values():
            (out / directory).mkdir(parents=True)
        live = live_feed()
        packages, problems = collect(out, live)
        index = write_apt_index(out)
        write_rpm_index(out, bool(signer))
        if signer:
            signer.sign(out)
        write_page(out, packages, index, bool(signer))
        for name in ("CydiaIcon.png", "mark.svg"):
            shutil.copy(HERE / name, out / name)
        (out / ".nojekyll").touch()
        feed = {"packages": [dataclasses.asdict(p) for p in packages], "key": signer.fingerprint if signer else None}
        (out / "feed.json").write_text(json.dumps(feed, indent=1) + "\n")
    finally:
        if signer:
            signer.close()

    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as file:
            file.write(f"changed={'true' if feed != live else 'false'}\n")
            file.write(f"problems={'; '.join(problems)}\n")
    print(f"{len(packages)} packages in {out}")


if __name__ == "__main__":
    main()
