#!/usr/bin/env bash
# Makes the key that signs the feed. Run it once, on your own computer, with
# gh logged in. The secret key goes straight to GitHub and into a backup file
# that you should move to a safe place; the public key becomes signing-key.asc.
set -euo pipefail
cd "$(dirname "$0")/.."

repo=${1:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}
backup=${2:-$HOME/apexsur-packages-secret-key.asc}
for file in signing-key.asc "$backup"; do
	if [[ -e $file ]]; then
		echo "$file is there already. Everybody would have to accept a new key, so this stops here." >&2
		exit 1
	fi
done

GNUPGHOME=$(mktemp -d)
export GNUPGHOME
trap 'gpgconf --kill all; rm -rf "$GNUPGHOME"' EXIT

# RSA, because the APT of old jailbroken devices knows nothing newer.
gpg --batch --quiet --passphrase '' --quick-generate-key \
	'apexsur packages <packages@apexsur.invalid>' rsa4096 sign never
(umask 077 && gpg --batch --armor --export-secret-keys >"$backup")
gh secret set APT_GPG_PRIVATE_KEY --repo "$repo" <"$backup"
gpg --armor --export >signing-key.asc

cat <<END

The secret key is in $repo, and a backup of it is in $backup.
Move the backup to a safe place: without it, a lost secret means a new key for everybody.

To start signing, commit the public key:

  git add signing-key.asc && git commit -m "Sign the feed" && git push
END
