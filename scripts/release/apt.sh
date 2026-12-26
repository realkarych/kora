#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
umask 022

fail() {
  echo "$1" >&2
  exit 1
}

[[ $# == 3 && -d $2 && -n $3 && ! -L $3 ]] || fail 'Usage: apt.sh VERSION DEB_DIR OUT'
version=$1
[[ $version =~ ^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$ ]] || fail 'Expected stable X.Y.Z'
scripts=$(dirname "$(realpath "$0")")
debs=$(realpath -e -- "$2")
out=$(realpath -m -- "$3")
mkdir -p -- "$(dirname "$out")"
stage=$(mktemp -d "$out.tmp.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
cd "$stage"
mkdir -p pool/main/k/kora
for arch in amd64 arm64; do
  name=kora_${version}_$arch.deb
  [[ -f $debs/$name && ! -L $debs/$name ]] || fail "Missing regular $name"
  package=pool/main/k/kora/$name
  install -m 644 "$debs/$name" "$package"
  metadata=$(dpkg-deb -f "$package" Package Version Architecture)
  [[ $metadata == "$(printf 'Package: kora\nVersion: %s\nArchitecture: %s' "$version" "$arch")" ]] ||
    fail "Incorrect metadata for $name"
  dpkg-deb --fsys-tarfile "$package" | tar -tf - > /dev/null
  index=dists/stable/main/binary-$arch
  mkdir -p "$index"
  dpkg-scanpackages --arch "$arch" --hash sha256 pool > "$index/Packages"
  gzip -n -c "$index/Packages" > "$index/Packages.gz"
done

python3 -I -B "$scripts/apt_release.py" "$version"
chmod 755 "$stage"
mv -T -- "$stage" "$out"
