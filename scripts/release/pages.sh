#!/usr/bin/env bash
set -euo pipefail
umask 022

[[ $# == 1 && -d $1 && ! -e $1/apt && ! -L $1/apt ]] || {
  echo 'Expected the built site with /apt reserved for Kora packages' >&2
  exit 1
}
repo=realkarych/kora
ref=refs/heads/gh-pages
remote=$(git ls-remote --refs origin "$ref" 'refs/tags/v*')
if ! grep -Eq $'\t'"$ref$" <<< "$remote"; then
  if grep -Eq 'refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$' <<< "$remote"; then
    releases="https://github.com/$repo/releases"
    latest=$(curl -qfsSI --proto '=https' --max-time 20 -o /dev/null \
      -w '%{http_code} %{redirect_url}' "$releases/latest")
    if [[ $latest != "302 $releases" ]]; then
      echo 'Missing signed APT metadata for a released version' >&2
      exit 1
    fi
  fi
  exit
fi

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
work=$(cd "$work" && pwd -P)
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
git init -q "$work/metadata"
git -C "$work/metadata" fetch --quiet --no-tags --depth=1 "$(git remote get-url origin)" "$ref"
read_metadata() {
  git -C "$work/metadata" show "FETCH_HEAD:apt/$1"
}

download() {
  curl -qfsSL --proto '=https' --max-time 120 --retry 2 --retry-max-time 60 \
    --max-filesize "$2" -o "$3" "https://github.com/$repo/releases/latest/download/$1"
}

apt="$work/apt"
stable="$apt/dists/stable"
pool="$apt/pool/main/k/kora"
mkdir -p "$stable/main"/binary-{arm64,amd64} "$pool"
read_metadata kora.asc > "$work/kora.asc"
read_metadata dists/stable/InRelease > "$work/InRelease"
read_metadata dists/stable/Release.gpg > "$work/Release.gpg"
read_metadata dists/stable/Release > "$stable/Release"
for arch in arm64 amd64; do
  for file in Packages Packages.gz; do
    index=main/binary-$arch/$file
    read_metadata "dists/stable/$index" > "$stable/$index"
  done
done

version=$(sed -n 's/^Version: //p' "$stable/Release")
[[ $version =~ ^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$ ]]
primary=$(gpg --batch --with-colons --show-keys "$work/kora.asc" |
  awk -F: '$1 == "pub" { primary=1 } $1 == "fpr" && primary { print $10; primary=0 }')
[[ $primary =~ ^[A-F0-9]{40}$ ]]
download kora.asc 1048576 "$work/release.asc"
cmp "$work/kora.asc" "$work/release.asc"
gpg --batch --dearmor --output "$work/keyring.gpg" "$work/kora.asc"
gpgv --keyring "$work/keyring.gpg" "$work/Release.gpg" "$stable/Release"
gpgv --keyring "$work/keyring.gpg" --output - "$work/InRelease" | cmp - "$stable/Release"

for arch in arm64 amd64; do
  file=kora_${version}_$arch.deb
  download "$file" 104857600 "$pool/$file"
done
scripts=$(cd "$(dirname "$0")" && pwd -P)
(cd "$apt" && python3 -I -B "$scripts/apt_release.py") | cmp - "$stable/Release"
mv "$work/kora.asc" "$apt/"
mv "$work/InRelease" "$work/Release.gpg" "$stable/"
mv "$apt" "$1/apt"
