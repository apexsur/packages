# Apexsur APT Repository

A flat APT package feed for Debian packages and jailbreak packages maintained by [apexsur](https://github.com/apexsur).

The landing page, with one-tap add links and the current package list, is at <https://apexsur.github.io/packages/>.

## Add to a jailbroken iOS device

Add this source in Cydia under **Sources → Edit → Add** (Sileo and Zebra work too):

`https://apexsur.github.io/packages/`

The iOS packages in this feed use the `iphoneos-arm` architecture.

## Add to Debian or Ubuntu

```bash
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL https://apexsur.github.io/packages/apexsur.gpg -o /etc/apt/keyrings/apexsur.gpg
echo 'deb [signed-by=/etc/apt/keyrings/apexsur.gpg] https://apexsur.github.io/packages/ ./' | sudo tee /etc/apt/sources.list.d/apexsur.list
sudo apt update
```

APT picks packages compatible with the machine's architecture.

> The feed is signed only once the `APT_GPG_PRIVATE_KEY` secret is configured (see below). Until then `apexsur.gpg` does not exist and the feed is unsigned; the landing page shows the matching instructions (`deb [trusted=yes] … ./`). Use `trusted=yes` only if you trust the repository and its maintainers.

## Moving from the old address

The feed used to be at `poopware-laboratories.github.io/pooplabs-apt-repo`. That address no longer serves it, and GitHub Pages does not redirect after a rename. Remove the old source, then add the new one as shown above:

```bash
sudo rm -f /etc/apt/sources.list.d/pooplabs.list /etc/apt/keyrings/pooplabs.gpg /etc/yum.repos.d/pooplabs.repo
```

Do not leave the old source in place: it is no longer part of this project. In Cydia, Sileo or Zebra, delete the old source from the list of sources.

## How the feed is built

`scripts/build-feed.sh` builds everything GitHub Pages serves. You can run it locally (needs `dpkg-dev`, `jq`, `python3`, `gpg`): `SKIP_UPSTREAM=1 OUT_DIR=/tmp/site scripts/build-feed.sh`.

It:

1. validates `debs/` — control data must be readable, files must be named `<package>_<version>_<architecture>.deb`, and a package/version/architecture can appear only once;
2. imports packages from other repositories listed in `upstream.json` (each repository's latest stable release, unless an entry pins a `release_tag`), verifying the asset's SHA-256 digest when GitHub provides one. If an upstream is unreachable, the copy already published is kept;
3. keeps only the newest version of each package/architecture (`KEEP_VERSIONS`);
4. writes `Packages` (`.gz`, `.bz2`, `.xz`) and a `Release` with MD5Sum, SHA1 and SHA256;
5. signs the feed (`InRelease`, `Release.gpg`) and publishes the public key (`apexsur.gpg`, `apexsur.gpg.asc`) when `APT_GPG_PRIVATE_KEY` is set;
6. renders `index.html` from `scripts/index.template.html` and the package list.

The workflow runs on pushes to `main`, on demand, and hourly; the hourly run only deploys when the package index changed. Pull requests run `.github/workflows/validate.yml`, which builds the feed without publishing it.

## Publish a package

1. Put the `.deb` directly in `debs/`, named `<package>_<version>_<architecture>.deb`.
2. **Always bump the version.** APT and Cydia treat an unchanged version as unchanged, so replacing a file under the same version never reaches users who already installed it.
3. Open a pull request. Merging to `main` publishes it.

To import a package from another repository's releases, add it to `upstream.json` (`package`, `repo`, and an `asset_pattern` regex).

## One-time setup

1. Open **Settings → Pages** and set the build and deployment source to **GitHub Actions**.
2. Run `scripts/generate-signing-key.sh` on a trusted machine and add the printed private key as the repository secret `APT_GPG_PRIVATE_KEY` (and `APT_GPG_PASSPHRASE` if you set a passphrase). The next workflow run signs the feed. Keep a backup of the key: if you lose it, every user must re-import a new one.
3. Recommended: protect `main` (require pull requests and the *Validate APT feed* check), since pushes to it publish to users.

## Desktop Ripple and RPM packages

Ripple desktop prereleases are pinned by `release_tag` in `upstream.json` and imported into the APT feed alongside the iOS packages. The desktop package is `ripple-native`; the iOS package keeps its existing identifier. This allows prereleases without silently following unrelated tags.

`rpm-upstream.json` pins RPM release assets. `scripts/build-rpm-feed.sh` verifies GitHub SHA-256 digests and RPM package names, then builds `rpm/repodata` using createrepo_c in the same Pages deployment. The RPM feed is currently unsigned (`gpgcheck=0`). Add it with:

```sh
sudo curl -fsSL https://apexsur.github.io/packages/rpm/apexsur.repo -o /etc/yum.repos.d/apexsur.repo
sudo dnf install ripple-native
```

Install `rpm` and `createrepo-c` alongside the existing build tools to build both feeds locally. `SKIP_UPSTREAM=1` remains an offline APT-only build; normal publication requires every pinned RPM asset to exist and match its digest.
