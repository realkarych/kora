#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
umask 022

fail() {
  echo "$1" >&2
  exit 1
}

[[ $# == 4 && -n $3 && -n $4 ]] || fail 'Usage: deb.sh VERSION ARCH BUNDLE_DIR OUT'
version=$1
arch=$2
bundle=$3
out=$4
[[ $version =~ ^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$ ]] || fail 'Expected stable X.Y.Z'
[[ $arch == amd64 || $arch == arm64 ]] || fail 'Expected amd64 or arm64'
[[ -d $bundle/runtime && -d $bundle/bin ]] || fail 'Missing bundle runtime or bin'

stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
root=$stage/package
app=$root/usr/lib/kora
mkdir -p "$app" "$root/usr/bin" "$root/DEBIAN"
cp -R --preserve=mode,timestamps,links -- "$bundle/." "$app/"
special=$(find "$app" ! -type d ! -type f ! -type l -print -quit)
[[ -z $special ]] || fail 'Invalid bundle file'
find "$app" -type l -print0 > "$stage/links"
while IFS= read -r -d '' link; do
  [[ $(readlink "$link") != /* && $(realpath -e "$link") == "$app/"* ]] ||
    fail 'Bundle link is absolute, broken or outside the bundle'
done < "$stage/links"
for command in kora kora-runner; do
  [[ -f $app/bin/$command && -s $app/bin/$command && -x $app/bin/$command ]] ||
    fail 'Missing executable launcher'
  ln -s "../lib/kora/bin/$command" "$root/usr/bin/$command"
done
python=$(find "$app/runtime" -regextype posix-extended -type f -executable -size +0c \
  -regex '.*/python(3(\.[0-9]+)?)?' -print -quit)
[[ -n $python ]] || fail 'Missing bundled Python'
chmod -R u=rwX,go=rX,a-s "$app"
size=$(du -sk --apparent-size "$root/usr")

cat > "$root/DEBIAN/control" <<CONTROL
Package: kora
Version: $version
Architecture: $arch
Maintainer: Kora maintainers <realkarych@users.noreply.github.com>
Section: devel
Priority: optional
Installed-Size: ${size%%[[:space:]]*}
Depends: libc6 (>= 2.36), libstdc++6
Homepage: https://github.com/realkarych/kora
Description: Control plane for graphs of coding-agent sessions
CONTROL

name=kora_${version}_$arch.deb
dpkg-deb --root-owner-group -Zxz -z3 --build "$root" "$stage/$name"
mkdir -p -- "$out"
mv -T -- "$stage/$name" "$out/$name"
