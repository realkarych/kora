#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
umask 077

fail() {
  echo "$1" >&2
  exit 1
}

repo=realkarych/kora
[[ $GITHUB_REPOSITORY == "$repo" && $GITHUB_REF == refs/heads/master &&
   $GITHUB_EVENT_NAME == workflow_run && $KORA_APT_FINGERPRINT =~ ^[0-9A-F]{40}$ ]] ||
  fail 'Publication requires the protected release environment'
work="$RUNNER_TEMP/kora-release"
candidate="$work/candidate"
assets="$candidate/assets"
apt="$candidate/apt"
tag=$(cat "$work/tag")
version=$(python3 -I scripts/release/version.py tag "$tag")
sha=$(cat "$candidate/revision")
review=$(cat "$work/review")
release=$(cat "$work/release-id")
marker="<!-- kora-packages $review -->"
fingerprint="APT signing key $KORA_APT_FINGERPRINT"
export GIT_AUTHOR_NAME='github-actions[bot]' GIT_AUTHOR_EMAIL='41898282+github-actions[bot]@users.noreply.github.com'
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

tap="$work/tap"
key="$work/tap-key"
trap 'rm -f -- "$key"' EXIT
printf '%s\n' "${KORA_TAP_DEPLOY_KEY:?Missing Homebrew deploy key}" > "$key"
unset KORA_TAP_DEPLOY_KEY
printf '%s\n' 'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl' > "$work/known_hosts"
git init --quiet -b master "$tap"
tap_git() {
  GIT_SSH_COMMAND="ssh -F /dev/null -i '$key' -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$work/known_hosts' -o GlobalKnownHostsFile=/dev/null" \
    git -C "$tap" "$@"
}
tap_git remote add origin git@github.com:realkarych/homebrew-tap.git
tap_git fetch --no-tags --depth=1 origin refs/heads/master
tap_git reset --mixed --quiet FETCH_HEAD
[[ $(tap_git ls-tree HEAD Formula) == '040000 tree '* ]] || fail 'Expected a formula directory'
formula=Formula/kora.rb
entry=$(tap_git ls-tree HEAD "$formula")
if [[ -n $entry ]]; then
  [[ $entry == '100644 blob '* ]] || fail 'Expected a regular Homebrew formula'
  tap_git show "HEAD:$formula" > "$work/old.rb"
  if ! cmp -s "$work/kora.rb" "$work/old.rb"; then
    old=$(sed -n 's/^  version "\([0-9.]*\)"$/\1/p' "$work/old.rb")
    [[ $old =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail 'Unrecognized Homebrew formula'
    jq -ne --arg old "$old" --arg new "$version" \
      'def parts: split(".") | map(tonumber); ($old|parts) < ($new|parts)' >/dev/null ||
      fail 'Refusing to replace the same or a newer Homebrew version'
  fi
fi
mkdir "$tap/Formula"
cp "$work/kora.rb" "$tap/$formula"
tap_git add -- "$formula"
tap_change=false
if ! tap_git diff --cached --quiet; then
  tap_git commit -qm "Publish Kora $tag for Homebrew"
  tap_change=true
fi

gh api "repos/$repo/pages" | jq -e '
  .build_type == "workflow" and .html_url == "https://realkarych.github.io/kora/"
' >/dev/null || fail 'Expected the Kora Pages workflow and domain'
gh api "repos/$repo/actions/workflows/pages.yml" --jq .state | grep -Fx active >/dev/null ||
  fail 'The Kora Pages workflow is unavailable'
git show HEAD:.github/workflows/pages.yml | grep -F 'scripts/release/pages.sh docs/dist' >/dev/null ||
  fail 'The Pages workflow must include the signed repository'

site="$work/site"
git init --quiet -b gh-pages "$site"
pages_git() {
  git -C "$site" "$@"
}
pages_git remote add origin "https://github.com/$repo.git"
pages_git config credential.https://github.com.helper '!gh auth git-credential'
pages_branch=$(pages_git ls-remote --heads origin refs/heads/gh-pages)
if [[ -n $pages_branch ]]; then
  pages_git fetch --no-tags --depth=1 origin refs/heads/gh-pages
  pages_git reset --mixed --quiet FETCH_HEAD
  pages_git show HEAD:apt/kora.asc > "$work/old.asc"
  cmp "$work/old.asc" "$apt/kora.asc" || fail 'Review APT key rotation separately'
  old=$(pages_git show HEAD:apt/dists/stable/Release | sed -n 's/^Version: //p')
  [[ $old =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail 'Unrecognized APT release'
  jq -ne --arg old "$old" --arg new "$version" \
    'def parts: split(".") | map(tonumber); ($old|parts) <= ($new|parts)' >/dev/null ||
    fail 'Refusing to roll back APT'
  if [[ $old == "$version" ]]; then
    pages_git show HEAD:apt/dists/stable/Release | cmp - "$apt/dists/stable/Release"
    for file in Release.gpg InRelease; do
      pages_git show "HEAD:apt/dists/stable/$file" > "$apt/dists/stable/$file"
    done
    gpg --batch --dearmor --output "$work/keyring.gpg" "$apt/kora.asc"
    gpgv --keyring "$work/keyring.gpg" "$apt/dists/stable/Release.gpg" "$apt/dists/stable/Release"
    gpgv --keyring "$work/keyring.gpg" --output - "$apt/dists/stable/InRelease" |
      cmp - "$apt/dists/stable/Release"
  fi
fi
mv "$apt/pool" "$work/pool"
mv "$apt" "$site/apt"
pages_git add apt
pages_change=true
if pages_git diff --cached --quiet; then
  pages_change=false
else
  pages_git commit -qm "Publish Kora $tag for APT"
fi

release_snapshot() {
  git fetch --quiet --no-tags origin "refs/tags/$tag"
  [[ $(git rev-parse 'FETCH_HEAD^{commit}') == "$sha" ]] || fail 'The approved tag moved'
  gh api "repos/$repo/releases/$release" > "$work/release"
  jq -e --arg tag "$tag" --arg marker "$marker" --arg key "$fingerprint" '
    .tag_name == $tag and .draft == false and .immutable == false
    and (.prerelease == true or
      (.prerelease == false and (.body | contains($marker) and contains($key))))
  ' "$work/release" >/dev/null || fail 'The pre-release changed'
}

gh api --paginate "repos/$repo/releases?per_page=100" | jq -se --arg tag "$tag" '
  def parts: ltrimstr("v") | split(".") | map(tonumber);
  add | all(.[] | select(.draft == false and .prerelease == false);
    (.tag_name | parts) <= ($tag | parts))
  and ([.[] | select(.tag_name == $tag)] | length == 1)
' >/dev/null || fail 'A newer or conflicting release exists'
release_snapshot
for asset in "$assets"/*; do
  hash=$(shasum -a 256 < "$asset")
  printf 'sha256:%s  %s\n' "${hash%% *}" "${asset##*/}" >> "$work/expected"
done
check_uploads() {
  jq -e 'all(.assets[]; .state == "uploaded" and (.name | test("^[A-Za-z0-9_.-]+$"))
    and (.digest | test("^sha256:[a-f0-9]{64}$")))' "$work/release" >/dev/null
  jq -r '.assets[] | "\(.digest)  \(.name)"' "$work/release" | LC_ALL=C sort > "$work/actual"
  LC_ALL=C comm -23 "$work/actual" "$work/expected" > "$work/unexpected"
  [[ ! -s $work/unexpected ]] || fail 'The release has conflicting assets'
}
LC_ALL=C sort -o "$work/expected" "$work/expected"
unfinished=$(jq -r 'select(.prerelease == true) | .assets[] |
  select(.state == "starter" and .size == 0 and .digest == null and
    .uploader.login == "github-actions[bot]") | [.id, .name] | @tsv' "$work/release")
if [[ -n $unfinished ]]; then
  IFS=$'\t' read -r id name <<< "$unfinished"
  [[ $id =~ ^[1-9][0-9]*$ && $name =~ ^[A-Za-z0-9_.-]+$ && -f $assets/$name ]] ||
    fail 'Unexpected incomplete upload'
  gh api "repos/$repo/releases/assets/$id" --method DELETE --silent
  release_snapshot
fi
check_uploads
if [[ $(jq -r .prerelease "$work/release") == true ]]; then
  for asset in "$assets"/*; do
    if ! jq -e --arg name "${asset##*/}" 'any(.assets[]; .name == $name)' "$work/release" >/dev/null; then
      gh api "https://uploads.github.com/repos/$repo/releases/$release/assets?name=${asset##*/}" \
        --method POST -H 'Content-Type: application/octet-stream' --input "$asset" --silent
    fi
  done
  release_snapshot
  check_uploads
  cmp "$work/expected" "$work/actual"
  jq -e --arg key "$fingerprint" --arg marker "$marker" --arg tag "$tag" '
    select(.prerelease == true) |
    {prerelease: false, make_latest: "true",
     body: ((.body // "") + "\n\n[Install Kora](https://github.com/realkarych/kora/blob/\($tag)/design/releases.md)\n\n\($key)\n\n\($marker)")}
  ' "$work/release" | gh api --method PATCH "repos/$repo/releases/$release" --input - --silent
  release_snapshot
  check_uploads
fi
cmp "$work/expected" "$work/actual"
jq -e '.prerelease == false and (.assets | length == 8)' "$work/release" >/dev/null
[[ $(gh api "repos/$repo/releases/latest" --jq .id) == "$release" ]] || fail 'Expected the approved release to be Latest'
if [[ $tap_change == true ]]; then
  tap_git push origin HEAD:refs/heads/master
fi
rm -- "$key"
trap - EXIT
if [[ $pages_change == true ]]; then
  pages_git push origin HEAD:gh-pages
fi
base=https://realkarych.github.io/kora/apt
served() {
  curl -qfsS --max-time 20 "$base/$1?v=$version&attempt=$2" -o "$work/published" &&
    cmp -s "$work/published" "$site/apt/$1"
}
if [[ $pages_change == true ]] || ! served dists/stable/InRelease 0 || ! served kora.asc 0; then
  gh workflow run pages.yml --repo "$repo" --ref master
fi
echo "Published $tag. Waiting for the signed Pages index."
for file in dists/stable/InRelease kora.asc; do
  for attempt in {1..60}; do
    if served "$file" "$attempt"; then
      break
    fi
    [[ $attempt != 60 ]] || fail "Pages has not served the reviewed $file yet"
    sleep 10
  done
done
for arch in amd64 arm64; do
  served "dists/stable/main/binary-$arch/Packages.gz" 0 ||
    fail "Pages did not serve the signed $arch index"
  package="kora_${version}_$arch.deb"
  curl -qfsS --max-time 180 "$base/pool/main/k/kora/$package" -o "$work/published"
  cmp -s "$work/published" "$assets/$package" || fail "Pages served different bytes for $package"
done
echo "Verified Kora $tag on GitHub Releases, Homebrew and APT."
