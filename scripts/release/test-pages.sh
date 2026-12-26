#!/usr/bin/env bash
set -euo pipefail

version=$1
candidate=$(cd "$2" && pwd -P)
scripts=$(cd "$(dirname "$0")" && pwd -P)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
work=$(cd "$work" && pwd -P)
export HOME="$work" GIT_CONFIG_NOSYSTEM=1 GIT_ALLOW_PROTOCOL=file
export GNUPGHOME="$work/key" PATH="$work/tools:$PATH"
export KORA_FIXTURE_ASSETS="$candidate/assets" KORA_FIXTURE_VERSION="$version"
mkdir -m 700 "$GNUPGHOME" "$work/tools" "$work/site"
echo documentation > "$work/site/index.html"
git init -q -b master "$work/metadata"
git init -q "$work/checkout"
cd "$work/checkout"
git remote add origin "$work/metadata"

printf '%s\n' '#!/usr/bin/env bash' > "$work/tools/curl"
cat >> "$work/tools/curl" <<'CURL'
set -euo pipefail
url=${@: -1}
output=${@: -2:1}
case "$url" in
  https://github.com/realkarych/kora/releases/latest)
    echo "302 $KORA_FIXTURE_LATEST"
    ;;
  https://github.com/realkarych/kora/releases/latest/download/kora.asc)
    cp "$KORA_FIXTURE_PUBLIC_KEY" "$output"
    ;;
  https://github.com/realkarych/kora/releases/latest/download/kora_"$KORA_FIXTURE_VERSION"_*.deb)
    cp "$KORA_FIXTURE_ASSETS/${url##*/}" "$output"
    ;;
  *) exit 1 ;;
esac
CURL
chmod +x "$work/tools/curl"
"$scripts/pages.sh" "$work/site"
[[ ! -e $work/site/apt ]]

git -C "$work/metadata" -c user.name=Test -c user.email=test@example.invalid commit -qm 'Tagged source' --allow-empty
git -C "$work/metadata" tag "v$version"
releases=https://github.com/realkarych/kora/releases
KORA_FIXTURE_LATEST="$releases" "$scripts/pages.sh" "$work/site"
[[ ! -e $work/site/apt ]]
if KORA_FIXTURE_LATEST="$releases/tag/v$version" "$scripts/pages.sh" "$work/site"; then exit 1; fi
git -C "$work/metadata" checkout -qb gh-pages

gpg --batch --passphrase '' --quick-generate-key 'Kora test <test@example.invalid>' ed25519 sign 1d
fingerprint=$(gpg --batch --with-colons --list-secret-keys | awk -F: '$1 == "fpr" {print $10}')
cp -R "$candidate/apt" "$work/metadata/"
"$scripts/sign-apt.sh" "$work/metadata/apt" "$fingerprint"
git -C "$work/metadata" add apt/dists apt/kora.asc
git -C "$work/metadata" -c user.name=Test -c user.email=test@example.invalid commit -qm 'Signed metadata'

if KORA_FIXTURE_PUBLIC_KEY="$work/site/index.html" "$scripts/pages.sh" "$work/site"; then exit 1; fi
[[ ! -e $work/site/apt ]]
KORA_FIXTURE_PUBLIC_KEY="$work/metadata/apt/kora.asc" "$scripts/pages.sh" "$work/site"

diff -r "$work/metadata/apt" "$work/site/apt"
grep -Fx documentation "$work/site/index.html"
if "$scripts/pages.sh" "$work/site"; then exit 1; fi
