#!/usr/bin/env bash
set -euo pipefail
umask 077

key=${KORA_APT_SIGNING_KEY:?Missing APT signing subkey}
passphrase=${KORA_APT_PASSPHRASE:?Missing signing passphrase}
unset KORA_APT_SIGNING_KEY KORA_APT_PASSPHRASE
candidate="$RUNNER_TEMP/kora-release/candidate"
GNUPGHOME=$(mktemp -d "$RUNNER_TEMP/kora-signing.XXXXXXXX")
export GNUPGHOME
trap 'gpgconf --kill gpg-agent; rm -rf -- "$GNUPGHOME"' EXIT
gpg --no-options --no-tty --batch --pinentry-mode loopback --passphrase-fd 3 \
  --import 3<<< "$passphrase" <<< "$key"
unset key
scripts/release/sign-apt.sh "$candidate/apt" "$KORA_APT_FINGERPRINT" --passphrase-stdin <<< "$passphrase"
cp "$candidate/apt/kora.asc" "$candidate/assets/kora.asc"
