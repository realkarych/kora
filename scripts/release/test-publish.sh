#!/usr/bin/env bash
set -euo pipefail
umask 077

export FIXTURE_TAG=$1
input=$(cd "$2" && pwd -P)
root=$(mktemp -d /tmp/kora-publish.XXXXXXXX)
root=$(cd "$root" && pwd -P)
export HOME=$root GNUPGHOME=$root/keys GIT_ALLOW_PROTOCOL=file GIT_CONFIG_NOSYSTEM=1
trap 'gpgconf --kill gpg-agent; rm -rf -- "$root"' EXIT
unset GH_TOKEN GITHUB_TOKEN GIT_CONFIG_GLOBAL GIT_DIR GIT_WORK_TREE
mkdir "$root"/{keys,bin,uploads,tap,checkout}
git config --global user.name Fixture
git config --global user.email release@example.invalid
git init -q -b master "$root/tap"
mkdir "$root/tap/Formula"
echo seqwall > "$root/tap/Formula/seqwall.rb"
git -C "$root/tap" add Formula
git -C "$root/tap" commit -qm 'Other formula'
git clone -q --bare "$root/tap" "$root/tap.git"
git config --global "url.$root/tap.git.insteadOf" git@github.com:realkarych/homebrew-tap.git
tar -cf - scripts/release .github/workflows/pages.yml | tar -xf - -C "$root/checkout"
cd "$root/checkout"
git init -q -b master
git add .
git commit -qm 'Release source'
git tag -a "$FIXTURE_TAG" -m 'Candidate version'
git clone -q --bare . "$root/kora.git"
git remote add origin "$root/kora.git"
git config --global "url.$root/kora.git.insteadOf" https://github.com/realkarych/kora.git
git commit --allow-empty -qm 'Master advanced while building'
git push -q origin HEAD:master

export GITHUB_SHA GITHUB_REPOSITORY=realkarych/kora GITHUB_REF=refs/heads/master
export GITHUB_EVENT_NAME=workflow_run GITHUB_EVENT_PATH="$root/event"
export GITHUB_OUTPUT="$root/output" GITHUB_STEP_SUMMARY="$root/summary"
GITHUB_SHA=$(git rev-parse HEAD)
git rev-parse HEAD^ > "$root/revision"
jq -n --arg sha "$(cat "$root/revision")" \
  '{workflow_run:{id:55,run_attempt:1,head_sha:$sha}}' > "$root/event"
(cd "$input" && zip -0qrDX "$root/candidate.zip" assets kora.rb apt/dists)
(cd "$root" && zip -0qDX candidate.zip revision)
shasum -a 256 < "$root/candidate.zip" | cut -d' ' -f1 > "$root/digest"
printf 'Original release notes\n' > "$root/notes"
printf '%s\n' '#!/usr/bin/env bash' > "$root/bin/gh"
cat >> "$root/bin/gh" <<'GH'
set -euo pipefail
sha=$(cat "$HOME/revision")
case "$1 $2" in
  'api repos/realkarych/kora/actions/runs/55')
    jq -n --arg sha "$sha" '{event:"release",path:".github/workflows/packages.yml",
      head_repository:{full_name:"realkarych/kora"},head_sha:$sha,run_attempt:1,
      status:"completed",conclusion:"success",actor:{login:"realkarych"}}' ;;
  'api repos/realkarych/kora/actions/runs/55/artifacts?per_page=100')
    jq -n --arg name "kora-$sha-1-88-$FIXTURE_TAG" --arg hash "$(cat "$HOME/digest")" \
      '{artifacts:[{id:66,name:$name,digest:("sha256:"+$hash),expired:false}]}' ;;
  'api repos/realkarych/kora/actions/artifacts/66/zip') cat "$HOME/candidate.zip" ;;
  'api repos/realkarych/kora/pages')
    echo '{"build_type":"workflow","html_url":"https://realkarych.github.io/kora/"}' ;;
  'api repos/realkarych/kora/actions/workflows/pages.yml') echo active ;;
  'api --paginate')
    [[ $3 == 'repos/realkarych/kora/releases?per_page=100' ]]
    gh api repos/realkarych/kora/releases/88 | jq -s '.' ;;
  'api repos/realkarych/kora/releases/88')
    pre=true
    if [[ -e "$HOME/latest" ]]; then pre=false; fi
    shopt -s nullglob
    for file in "$HOME"/uploads/*; do
      hash=$(shasum -a 256 < "$file")
      jq -nc --arg file "${file##*/}" --arg hash "${hash%% *}" \
        '{name:$file,digest:("sha256:"+$hash),state:"uploaded"}'
    done | jq -s --arg tag "$FIXTURE_TAG" --argjson pre "$pre" --rawfile notes "$HOME/notes" \
      '{id:88,tag_name:$tag,draft:false,prerelease:$pre,immutable:false,body:$notes,
        target_commitish:"master",author:{login:"realkarych"},assets:.}' ;;
  'release upload')
    [[ $3 == "$FIXTURE_TAG" && $5 == realkarych/kora && ! -e $HOME/latest ]]
    [[ ! -e "$HOME/uploads/${6##*/}" ]]
    if [[ -e $HOME/interrupt && $6 == *darwin-arm64* ]]; then exit 9; fi
    cp "$6" "$HOME/uploads/" ;;
  'api --method')
    [[ $3 == PATCH && $4 == repos/realkarych/kora/releases/88 && ! -e $HOME/latest ]]
    jq -er 'select(.prerelease == false and .make_latest == "true") | .body' > "$HOME/notes"
    touch "$HOME/latest" ;;
  'api repos/realkarych/kora/releases/latest') test -e "$HOME/latest"; echo 88 ;;
  'workflow run')
    [[ $3 == pages.yml && $5 == realkarych/kora && $7 == master && -e $HOME/latest ]]
    mkdir "$HOME/site"
    scripts/release/pages.sh "$HOME/site" ;;
  *) exit 99 ;;
esac
GH
printf '%s\n' '#!/usr/bin/env bash' > "$root/bin/curl"
cat >> "$root/bin/curl" <<'CURL'
set -euo pipefail
if [[ ${@: -1} == https://github.com/realkarych/kora/releases/latest/download/* ]]; then
  url=${@: -1}
  cp "$HOME/uploads/${url##*/}" "${@: -2:1}"
else
  url=${@: -3:1}
  [[ $url == https://realkarych.github.io/kora/apt/* && ${@: -2:1} == -o ]]
  path=${url#*/apt/}
  cp "$HOME/site/apt/${path%%\?*}" "${@: -1}"
fi
CURL
chmod 700 "$root/bin/"*
export PATH="$root/bin:$PATH"
export KORA_APT_PASSPHRASE=fixture KORA_TAP_DEPLOY_KEY=fixture
export KORA_APT_FINGERPRINT KORA_APT_SIGNING_KEY
fixture_key() {
  gpg --batch --pinentry-mode loopback --passphrase-fd 3 "$@" 3<<< "$KORA_APT_PASSPHRASE"
}
fixture_key --quick-generate-key 'Fixture <test@example.invalid>' ed25519 cert 1d
KORA_APT_FINGERPRINT=$(gpg --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10}')
fixture_key --quick-add-key "$KORA_APT_FINGERPRINT" ed25519 sign 1d
KORA_APT_SIGNING_KEY=$(fixture_key --armor --export-secret-subkeys "$KORA_APT_FINGERPRINT")
prepare() {
  export RUNNER_TEMP
  RUNNER_TEMP=$(mktemp -d "$root/run.XXXXXXXX")
  scripts/release/candidate.sh download
  scripts/release/sign-candidate.sh
}

scripts/release/candidate.sh review
export APPROVED
APPROVED=$(sed -n 's/^review=//p' "$GITHUB_OUTPUT")
grep -Fx "tag=$FIXTURE_TAG" "$GITHUB_OUTPUT"
if APPROVED=changed scripts/release/candidate.sh download; then exit 1; fi
git -C "$root/kora.git" tag -f "$FIXTURE_TAG" HEAD
if scripts/release/candidate.sh download; then exit 1; fi
git -C "$root/kora.git" tag -f "$FIXTURE_TAG" HEAD^
prepare
touch "$root/interrupt"
if scripts/release/publish.sh; then exit 1; fi
test -s "$root/uploads/SHA256SUMS"
test ! -e "$root/latest"
rm "$root/interrupt"
prepare
scripts/release/publish.sh
git -C "$root/tap.git" show HEAD:Formula/kora.rb | cmp - "$input/kora.rb"
git -C "$root/tap.git" show HEAD:Formula/seqwall.rb | grep -Fx seqwall
git -C "$root/kora.git" show gh-pages:apt/kora.asc | cmp - "$root/uploads/kora.asc"
grep -Fx 'Original release notes' "$root/notes"
grep -Fx "APT signing key $KORA_APT_FINGERPRINT" "$root/notes"
test "$(find "$root/uploads" -type f | wc -l)" -eq 8
test -e "$root/latest"

prepare
scripts/release/publish.sh
test "$(git -C "$root/tap.git" rev-list --count HEAD)" -eq 2
test "$(git -C "$root/kora.git" rev-list --count gh-pages)" -eq 1
