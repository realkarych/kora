#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
umask 077

fail() {
  echo "$1" >&2
  exit 1
}

[[ $# == 2 && -d $1 && ! -L $1 ]] || fail 'Usage: sign-apt.sh OUT FINGERPRINT'
[[ $2 =~ ^[[:xdigit:]]{40}$ ]] || fail 'Expected a full primary fingerprint'
fingerprint=$(printf '%s' "$2" | tr 'a-f' 'A-F')
[[ ${GNUPGHOME:-} == /* && -d $GNUPGHOME && -O $GNUPGHOME && ! -L $GNUPGHOME ]] ||
  fail 'Set GNUPGHOME to an isolated private directory'
home=$(cd -P "$GNUPGHOME" && pwd -P)
[[ -n $(find "$home" -prune -perm 0700 -print) ]] || fail 'GNUPGHOME must have mode 0700'
scripts=$(cd -P "$(dirname "$0")" && pwd -P)
cd -P "$1"
[[ ! $home -ef "$HOME/.gnupg" && $home != "$PWD" && $home != "$PWD/"* && $PWD != "$home/"* ]] ||
  fail 'Use a separate signing home'

stage=$(mktemp -d "$PWD/../.kora-sign.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
python3 -I -B "$scripts/apt_release.py" > "$stage/Release"
gpg=(gpg --no-options --batch --no-tty --homedir "$home")
"${gpg[@]}" --armor --output "$stage/kora.asc" --export "$fingerprint"
[[ -s $stage/kora.asc ]] || fail 'Missing signing key'
primary=$("${gpg[@]}" --with-colons --show-keys "$stage/kora.asc" |
  awk -F: '$1 == "pub" { primary=1 } $1 == "fpr" && primary { print $10; primary=0 }')
[[ $primary == "$fingerprint" ]] || fail 'Signing key does not match primary fingerprint'
"${gpg[@]}" --output "$stage/keyring.gpg" --dearmor "$stage/kora.asc"

stable=dists/stable
sign=(gpg --no-options --homedir "$home" --local-user "$fingerprint" --digest-algo SHA256)
"${sign[@]}" --output "$stage/Release.gpg" --armor --detach-sign "$stage/Release"
"${sign[@]}" --output "$stage/InRelease" --clearsign "$stage/Release"
gpgv --keyring "$stage/keyring.gpg" "$stage/Release.gpg" "$stable/Release"
gpgv --keyring "$stage/keyring.gpg" "$stage/InRelease"
chmod 644 "$stage/kora.asc" "$stage/Release.gpg" "$stage/InRelease"
mv "$stage/kora.asc" .
mv "$stage/Release.gpg" "$stage/InRelease" "$stable/"
