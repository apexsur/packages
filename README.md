# apexsur packages

The APT and RPM feed of [apexsur](https://github.com/apexsur), for Debian, Ubuntu, Fedora and jailbroken iOS.

**To install something, go to <https://apexsur.github.io/packages/>.** It has the packages and the commands to copy.

The feed used to be at `poopware-laboratories.github.io/pooplabs-apt-repo`. That address is no longer part of this project: [remove it](https://apexsur.github.io/packages/#moving), then add the new one.

## What is where

| Path | Holds |
|---|---|
| `sources.toml` | The repositories whose releases go into the feed |
| `debs/` | Packages that have no such repository |
| `feed/build.py` | Builds the feed |
| `feed/index.template.html` | The page |
| `feed/test_build.py` | The tests |
| `feed/setup-signing.sh` | Makes the signing key, once |

## Publish a package

**From a repository's releases:** add it to `sources.toml`. From then on, every new release is picked up on its own, within some hours, because GitHub runs the hourly schedule late or not at all when it is busy. To get it now, run *Publish APT feed* by hand.

**From a file:** put the `.deb` in `debs/`, named `<package>_<version>_<architecture>.deb`. Always raise the version: with the same one, nobody who has the package gets the new file.

Then open a pull request. Its check builds the whole feed, and attaches it to the run for you to look at. Merging publishes it.

## What the build makes sure of

- **Every download is checked** against the checksum that GitHub gives for it, and against the name inside the package.
- **Renames are followed.** Sources are known by their GitHub `id`, so another repository that takes an old name can't publish here. The feed's own address comes from this repository's name.
- **A source that fails holds up nobody.** Its packages stay as they are in the live feed, the others are updated, and the run turns red. If there is no live copy to keep, nothing is published.
- **A signed feed stays signed.** Once `signing-key.asc` is here, the build stops rather than publish without that key.
- **`feed.json`** lists everything that is published. On schedule, the feed is only deployed when that changes.

## Sign the feed

Until this is done, users have to add the feed with `trusted=yes`, which skips the check. On a computer with `gpg` and a logged in `gh`:

```sh
feed/setup-signing.sh
git add signing-key.asc && git commit -m "Sign the feed" && git push
```

The script stores the secret key as `APT_GPG_PRIVATE_KEY` and leaves you a backup file. **Keep that somewhere safe.** If both are lost, every user has to accept a new key. The page then shows the instructions for a signed feed by itself, and feeds that were added with `trusted=yes` keep working.

## Work on it

```sh
sudo apt install dpkg-dev rpm createrepo-c
python3 -m unittest discover -s feed
GH_TOKEN=$(gh auth token) python3 feed/build.py --preview   # writes _site/
```

In *Settings → Pages*, the source has to be *GitHub Actions*.
