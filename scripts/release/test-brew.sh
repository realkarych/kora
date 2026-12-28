#!/bin/bash
set -euo pipefail

if [[ $# != 2 ]]; then
    echo 'Usage: scripts/release/test-brew.sh VERSION ASSET_DIR' >&2
    exit 2
fi
version=$1
assets=$2
case $(uname -s) in
    Darwin) os=darwin ;;
    Linux) os=linux ;;
    *) exit 1 ;;
esac
case $(uname -m) in
    arm64|aarch64) arch=arm64 ;;
    x86_64) arch=amd64 ;;
    *) exit 1 ;;
esac
name=kora-$version-$os-$arch
repository=$(brew --repository)
mkdir -p "$PWD/build"
work=$(mktemp -d "$PWD/build/kora-brew.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
work=$(cd "$work" && pwd -P)
prefix=$work/brew
tap=$prefix/Library/Taps/fixture/homebrew-tap/Formula
"$(dirname "$0")/brew.sh" "$version" "$assets" > "$work/kora.rb"
mkdir -p "$tap" "$prefix/Library/Taps/homebrew/homebrew-core/Formula" "$prefix/bin" "$work/home" "$work/tmp"
sed 's|https://github.com/realkarych/kora/releases/download/v[0-9.]*/|file://#{__dir__}/|g' "$work/kora.rb" > "$tap/kora.rb"
[[ $(grep -c 'url "file://' "$tap/kora.rb") == 4 ]]
cp "$assets/$name.tar.gz" "$tap/"
cp "$repository/bin/brew" "$prefix/bin/"
cp -R "$repository/Library/Homebrew" "$prefix/Library/"

fixture_brew() {
    env -i HOME="$work/home" PATH=/usr/bin:/bin:/usr/sbin:/sbin \
        HOMEBREW_CACHE="$work/cache" HOMEBREW_LOGS="$work/logs" HOMEBREW_TEMP="$work/tmp" \
        HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1 HOMEBREW_NO_INSTALL_FROM_API=1 \
        HOMEBREW_NO_INSTALL_CLEANUP=1 GIT_ALLOW_PROTOCOL=file \
        "$prefix/bin/brew" "$@"
}

cd "$work"
[[ $(fixture_brew --prefix) == "$prefix" ]]
[[ $(fixture_brew --repository) == "$prefix" ]]

fixture_brew install --formula fixture/tap/kora

archive=$prefix/Cellar/kora/$version/libexec/$name.tar.gz
cmp "$tap/$name.tar.gz" "$archive"
[[ -x $prefix/bin/kora && -x $prefix/bin/kora-runner ]]

chmod g+w "$prefix/Cellar"
home="$work/user home"
base=$home/.kora-homebrew
mkdir -m 700 "$home"
launch() {
    env -i HOME="$home" PATH=/usr/bin:/bin TMPDIR="$work/tmp" "$prefix/bin/kora" "$@"
}

reported=$(launch --version)

[[ $reported == "kora $version" && ! -e $base ]]

without_home() {
    local status=0

    env -i PATH=/usr/bin:/bin KORA_STATE_DIR="$work/state" "$@" "$prefix/bin/kora" runs --json >output 2>error || status=$?

    [[ $status == 1 && ! -s output && ! -e $work/state ]]
    grep -Fxq 'kora: set HOME to your home directory to run the Homebrew installation' error
    [[ $(env -i PATH=/usr/bin:/bin "$@" "$prefix/bin/kora" --version) == "$reported" ]]
}

without_home
without_home HOME=

expect_refusal() {
    if launch --help >output 2>error; then
        echo 'Expected the launcher to refuse an unsafe installation' >&2
        exit 1
    fi
    grep -q 'unsafe or incomplete Homebrew installation' error
}

ln -s "$work/home" "$base"

expect_refusal

rm "$base"
mv "$archive" original
printf 'damaged' > "$archive"

expect_refusal

[[ -z $(ls -A "$base") ]]
mv -f original "$archive"

status=0
launch --help >first 2>first.err &
first=$!
launch --help >second 2>second.err &
second=$!
wait "$first" || status=1
wait "$second" || status=1

[[ $status == 0 && ! -s first.err && ! -s second.err ]]
grep -q kora first
grep -q kora second
shopt -s dotglob
roots=("$base"/*)
[[ ${#roots[@]} == 1 && ${roots[0]} == "$base/$name-"* ]]
root=${roots[0]}
[[ $(env -i HOME="$home" PATH=/usr/bin:/bin TMPDIR="$work/tmp" "$root/bin/kora" --version) == "kora $version" ]]
[[ -x $root/bin/kora-runner ]]
[[ $(env -i HOME="$home" PATH=/usr/bin:/bin "$prefix/bin/kora-runner" --version) == "kora-runner $version" ]]
if [[ $os-$arch == darwin-arm64 ]]; then
    release=$root/runtime/kora-release
    [[ $(find "$root/runtime" -prune -type d -perm 0700) == "$root/runtime" ]]
    [[ $(find "$release" -prune -type d -perm 0700) == "$release" ]]
    for file in manifest.json kora.whl; do
        [[ $(find "$release/$file" -prune -type f -perm 0600) == "$release/$file" ]]
        tar -xOzf "$archive" "$name/runtime/kora-release/$file" | cmp - "$release/$file"
    done
fi

mv "$archive" original

launch --help >reused

grep -q kora reused
mv original "$archive"

mv "$root" saved
ln -s "$work/saved" "$root"

expect_refusal

[[ -L $root ]]
