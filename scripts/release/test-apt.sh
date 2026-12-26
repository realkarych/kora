#!/usr/bin/env bash
set -euo pipefail

scripts=$(cd "$(dirname "$0")" && pwd -P)
builder=python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149
ubuntu=ubuntu@sha256:73b999393d07f2bf65a40373778a44dc9a6d54ad7718d29247d8ff9413c4d6a8
inputs=(-v "$scripts:/release:ro")
if [[ $# == 2 && -d $2 ]]; then
  version=$1
  inputs+=(-v "$(cd "$2" && pwd -P):/debs:ro")
elif [[ $# == 0 ]]; then
  version=1.2.3
else
  echo 'Usage: test-apt.sh [VERSION DEB_DIR]' >&2
  exit 2
fi

volume=$(docker volume create)
trap 'docker volume rm "$volume" > /dev/null' EXIT
run=(docker run --pull never --network none --rm -i -v "$volume:/output")
"${run[@]}" "${inputs[@]}" "$builder" bash -seu -o pipefail -- "$version" <<'BUILD'
version=$1
cd /tmp

refuse() {
  if "$@"; then
    echo "Expected refusal by $1" >&2
    exit 1
  fi
}

if [[ ! -d /debs ]]; then
  umask 077
  mkdir -p bundle/{bin,runtime/bin,runtime/lib/python3.11/lib-dynload}
  cp /usr/local/bin/python3.11 bundle/runtime/bin/python3
  cp /usr/local/lib/libpython3.11.so.1.0 bundle/runtime/lib/
  strip bundle/runtime/lib/libpython3.11.so.1.0
  cp -R /usr/local/lib/python3.11/{encodings,os.py} bundle/runtime/lib/python3.11/
  ln -s python3 bundle/runtime/bin/python
  echo "$version" > bundle/runtime/version
  printf '%s\n' '#!/bin/sh' > bundle/bin/kora
  cat >> bundle/bin/kora <<'LAUNCHER'
runtime=$(dirname "$(readlink -f "$0")")/../runtime
exec "$runtime/bin/python" -I -S -B -c '
import sys
assert sys.argv[3:] == ["--version"]
with open(sys.argv[1]) as version:
    print(sys.argv[2], version.read().strip())
' "$runtime/version" "$(basename "$0")" "$@"
LAUNCHER
  cp bundle/bin/kora bundle/bin/kora-runner
  chmod -R go-rwx bundle
  chmod 700 bundle/bin/*

  refuse /release/deb.sh "v$version" arm64 bundle /debs
  refuse /release/deb.sh "$version" x86_64 bundle /debs
  ln -s /bin/sh bundle/external
  refuse /release/deb.sh "$version" amd64 bundle /debs
  unlink bundle/external
  /release/deb.sh "$version" amd64 bundle /debs
  refuse /release/apt.sh "$version" /debs /output/apt
  cp "/debs/kora_${version}_amd64.deb" "/debs/kora_${version}_arm64.deb"
  refuse /release/apt.sh "$version" /debs /output/apt

  [[ ! -e /output/apt ]]
  /release/deb.sh "$version" arm64 bundle /debs
fi

/release/apt.sh "$version" /debs /output/apt
cd /output/apt
[[ ! -e kora.asc && ! -e dists/stable/InRelease && ! -e dists/stable/Release.gpg ]]

export GNUPGHOME
GNUPGHOME=$(mktemp -d)
gpg --batch --passphrase '' --quick-generate-key 'Kora test <test@example.invalid>' ed25519 sign 1d
fingerprint=$(gpg --batch --with-colons --list-secret-keys | awk -F: '$1 == "fpr" {print $10}')
refuse env -u GNUPGHOME /release/sign-apt.sh . "$fingerprint"
chmod 755 "$GNUPGHOME"
refuse /release/sign-apt.sh . "$fingerprint"
chmod 700 "$GNUPGHOME"
ln -s "$GNUPGHOME" /tmp/linked
refuse env GNUPGHOME=/tmp/linked /release/sign-apt.sh . "$fingerprint"
refuse /release/sign-apt.sh . 0000000000000000000000000000000000000000
package=pool/main/k/kora/kora_${version}_amd64.deb
size=$(stat -c %s "$package")
echo x >> "$package"
refuse /release/sign-apt.sh . "$fingerprint"
truncate -s "$size" "$package"
[[ ! -e kora.asc && ! -e dists/stable/InRelease && ! -e dists/stable/Release.gpg ]]

/release/sign-apt.sh . "$fingerprint"

gpg --batch --dearmor < kora.asc > /tmp/public.gpg
gpgv --keyring /tmp/public.gpg dists/stable/Release.gpg dists/stable/Release
gpgv --keyring /tmp/public.gpg --output /tmp/verified dists/stable/InRelease
cmp dists/stable/Release /tmp/verified
BUILD

for client in "$builder" "$ubuntu"; do
  "${run[@]}" "$client" bash -seu -o pipefail -- "$version" <<'INSTALL'
version=$1
arch=$(dpkg --print-architecture)
grep '^PRETTY_NAME=' /etc/os-release
cd /output/apt
install -m 644 kora.asc /etc/apt/keyrings/kora.asc
echo 'deb [signed-by=/etc/apt/keyrings/kora.asc] file:/output/apt stable main' > /tmp/kora.list
options=(-o Dir::Etc::sourcelist=/tmp/kora.list -o Dir::Etc::sourceparts=-
  -o APT::Architectures::=amd64 -o APT::Architectures::=arm64)
apt=(apt-get "${options[@]}" -o APT::Update::Error-Mode=any)
cp dists/stable/InRelease /tmp/original
sed -i 's/^Label: Kora$/Label: Changed/' dists/stable/InRelease

if "${apt[@]}" update > /tmp/rejected 2>&1; then
  echo 'APT accepted a modified InRelease' >&2
  exit 1
fi

grep -F BADSIG /tmp/rejected
cp /tmp/original dists/stable/InRelease
"${apt[@]}" update
for target in amd64 arm64; do
  apt-cache "${options[@]}" show "kora:$target=$version" |
    grep -Fx "Filename: pool/main/k/kora/kora_${version}_$target.deb"
done

package=pool/main/k/kora/kora_${version}_$arch.deb
head -c 1 "$package" > /tmp/first-byte
printf 'X' | dd of="$package" conv=notrunc status=none

if "${apt[@]}" install -y --download-only "kora=$version" > /tmp/rejected 2>&1; then
  echo 'APT accepted a modified package' >&2
  exit 1
fi

grep -F 'Hash Sum mismatch' /tmp/rejected
dd if=/tmp/first-byte of="$package" conv=notrunc status=none
"${apt[@]}" install -y --no-install-recommends "kora=$version"

[[ $(dpkg-query -W -f='${Version} ${Architecture}' kora) == "$version $arch" ]]
install -d -o nobody -m 700 /tmp/home
cd /tmp/home
for tool in kora kora-runner; do
  [[ $(readlink -f "/usr/bin/$tool") == "/usr/lib/kora/bin/$tool" ]]
  actual=$(runuser -u nobody -- env -i HOME=/tmp/home PATH=/usr/bin:/bin "$tool" --version)
  echo "$actual"
  [[ $actual == "$tool $version" ]]
done
INSTALL
done
