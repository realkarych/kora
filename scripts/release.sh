#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
repo=realkarych/kora
action=${1:-help}

fail() {
  echo "$1" >&2
  exit 1
}

usage() {
  cat <<'USAGE'
scripts/release.sh bump patch|minor|major [--local]
scripts/release.sh prepare
scripts/release.sh status
scripts/release.sh publish --reviewed REVIEW_ID --live-report FILE

Run from the clean release revision. See design/releases.md.
USAGE
}

case "$action" in
  help|-h|--help) usage; exit ;;
  bump)
    [[ $# == 2 || ( $# == 3 && $3 == --local ) ]] || fail 'Expected a bump and optional --local'
    [[ $2 == major || $2 == minor || $2 == patch ]] || fail 'Expected patch, minor or major'
    ;;
  prepare|status) [[ $# == 1 ]] || fail 'Unexpected arguments' ;;
  publish)
    [[ $# == 5 && $2 == --reviewed && $4 == --live-report ]] ||
      fail 'Pass the review ID from status and your live compatibility report'
    ;;
  *) usage >&2; exit 64 ;;
esac

version_tool() {
  uv run --no-project --python '>=3.11' --no-config python -I scripts/release/version.py "$@"
}

changes=$(git status --porcelain)
[[ -z $changes ]] || fail 'Use a clean Kora checkout'
sha=$(git rev-parse HEAD)
version=$(version_tool check)
tag=v$version
git fetch --no-tags origin refs/heads/master:refs/remotes/origin/master
if [[ $action == bump || $action == prepare ]]; then
  [[ $sha == "$(git rev-parse origin/master)" ]] || fail 'Start from current origin/master'
else
  git merge-base --is-ancestor "$sha" origin/master || fail 'Revision is not on master'
fi

if [[ $action == bump ]]; then
  if [[ $(uv --version) != "uv 0.13.15 "* ]]; then
    case "$(uname -s)-$(uname -m)" in
      Darwin-arm64) target=aarch64-apple-darwin ;;
      Darwin-x86_64) target=x86_64-apple-darwin ;;
      Linux-aarch64) target=aarch64-unknown-linux-gnu ;;
      Linux-x86_64) target=x86_64-unknown-linux-gnu ;;
      *) fail 'Install uv 0.13.15 to update the lockfile' ;;
    esac
    tools=$(mktemp -d)
    trap 'rm -rf -- "$tools"' EXIT
    archive=$(RUNNER_TEMP="$tools" python3 scripts/ci/acquire.py fetch "$tools/cache" "uv-0.13.15-$target")
    tar -xOzf "$archive" "uv-$target/uv" > "$tools/uv"
    chmod 700 "$tools/uv"
    export PATH="$tools:$PATH"
  fi
  next=$(uv version --bump "$2" --dry-run --no-sync --short)
  [[ $next =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && $next != "$version" ]] || fail 'Invalid next version'
  branch="release/v$next"
  tree="$HOME/src/worktrees/kora/release-$next"
  mkdir -p "$(dirname "$tree")"
  git worktree add --no-track "$tree" -b "$branch" origin/master
  cd "$tree"
  uv version --bump "$2" --no-sync
  bumped=$(version_tool sync "$version")
  [[ $bumped == "$next" ]] || fail 'Version changed during bump'
  uv lock --check
  [[ $(git diff --numstat -- uv.lock) == $'1\t1\tuv.lock' ]] ||
    fail 'Resolve dependency changes separately from the version bump'
  git add pyproject.toml uv.lock web/package.json tests/fixtures/provider_tooling/project.toml
  git diff --cached --check
  title="Bump Kora to $next"
  git commit -m "$title"
  echo "Prepared $branch in $tree"
  if [[ $# == 2 ]]; then
    git push -u origin "$branch"
    gh pr create --repo "$repo" --base master --head "$branch" --title "$title" \
      --body "Prepare Kora $next for release qualification. Checked the lockfile, CLI, web and fixture versions. Review the package jobs before merging. No tag or publication."
  fi
  exit
fi

echo "Kora $tag at $sha"
review=$sha
complete=true
for workflow in ci storage conformance-lifetime packages; do
  run=$(gh api -X GET "repos/$repo/actions/workflows/$workflow.yml/runs" \
    -f branch=master -f event=workflow_dispatch -f head_sha="$sha" -F per_page=1 \
    --jq '.workflow_runs[0]')
  if [[ -z $run || $run == null ]]; then
    if [[ $action == prepare ]]; then
      gh workflow run "$workflow.yml" --repo "$repo" --ref master
    else
      echo "Missing $workflow for $sha"
    fi
    complete=false
    continue
  fi
  jq -e --arg sha "$sha" --arg workflow ".github/workflows/$workflow.yml" '
    .head_sha == $sha and .event == "workflow_dispatch" and .head_branch == "master"
    and .path == $workflow and (.id | type == "number") and (.run_attempt | type == "number")
  ' <<< "$run" >/dev/null
  id=$(jq -r .id <<< "$run")
  attempt=$(jq -r .run_attempt <<< "$run")
  state=$(jq -r '.conclusion // .status' <<< "$run")
  echo "$workflow $state https://github.com/$repo/actions/runs/$id/attempts/$attempt"
  if [[ $state != success ]]; then
    complete=false
    continue
  fi
  case $workflow in
    ci) count=0 ;;
    conformance-lifetime) count=4 ;;
    *) count=9 ;;
  esac
  gh api --paginate "repos/$repo/actions/runs/$id/attempts/$attempt/jobs?per_page=100" |
    jq -se --argjson count "$count" '
      [.[].jobs[]] as $jobs |
      ($jobs | length) > 0 and ($jobs | length) == .[0].total_count
      and ($count == 0 or ($jobs | length) == $count)
      and all($jobs[]; .conclusion == "success")
    ' >/dev/null || fail "Incomplete jobs for $workflow"
  review="$review-$id.$attempt"
  if [[ $workflow == packages ]]; then
    artifact=$(gh api "repos/$repo/actions/runs/$id/artifacts?per_page=100" |
      jq -ce --arg name "kora-$sha-$attempt" '
        [.artifacts[] | select(.name == $name and .expired == false)]
        | select(length == 1) | .[0] | select((.id | type == "number")
        and (.digest | test("^sha256:[0-9a-f]{64}$")))') || fail 'Missing candidate'
    artifact_id=$(jq -r .id <<< "$artifact")
    digest=$(jq -r .digest <<< "$artifact")
    review="$review-$artifact_id"
    echo "Candidate https://github.com/$repo/actions/runs/$id/artifacts/$artifact_id $digest"
  fi
done

if [[ $action == prepare ]]; then
  [[ $sha == "$(gh api "repos/$repo/commits/master" --jq .sha)" ]] ||
    fail 'Master moved. Check which runs belong to your revision.'
  echo 'Inspect scripts/release.sh status before publishing.'
  exit
fi
[[ $complete == true ]] || fail 'Qualification is incomplete'
echo "Review ID $review"
if [[ $action == status ]]; then exit; fi
[[ $3 == "$review" ]] || fail 'Review the current evidence and candidate again'
owner=$(gh api user --jq .login)
[[ $owner == realkarych || $owner == klukashka ]] || fail 'Only a release owner can publish'
if [[ ! -f $5 || ! -s $5 ]] || ! grep -Fq -- "$sha" "$5" ||
  ! grep -Fq -- 'Codex 0.179.0' "$5" || ! grep -Fq -- 'Pi 1.10.0' "$5"; then
  fail 'Document the exact revision and both harness versions in the live report'
fi

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
work=$(cd "$work" && pwd -P)
candidate="$work/candidate"
assets="$candidate/assets"
apt="$candidate/apt"
gh api "repos/$repo/actions/artifacts/$artifact_id/zip" > "$work/candidate.zip"
version_tool unpack "$work/candidate.zip" "$digest" "$candidate" "$sha"
scripts/release/brew.sh "$version" "$assets" > "$work/kora.rb"
cmp "$work/kora.rb" "$candidate/kora.rb"
scripts/release/sign-apt.sh "$apt" "${KORA_APT_FINGERPRINT:?Set the dedicated Kora APT key fingerprint}"

tap=realkarych/homebrew-tap
tap_api="repos/$tap/contents/Formula"
blob=$(gh api "repos/$tap/git/trees/master?recursive=1" --jq '
  if .truncated != false then error("Incomplete tap tree")
  else .tree[] | select(.path == "Formula/kora.rb") |
    if .mode == "100644" then .sha else error("Expected a regular formula") end
  end')
tap_change=true
tap_args=()
if [[ -n $blob ]]; then
  [[ $blob =~ ^[a-f0-9]{40}$ ]] || fail 'Invalid Homebrew formula ID'
  gh api "repos/$tap/git/blobs/$blob" -H 'Accept: application/vnd.github.raw+json' > "$work/old.rb"
  [[ $(git hash-object "$work/old.rb") == "$blob" ]] || fail 'Homebrew formula mismatch'
  if cmp -s "$work/kora.rb" "$work/old.rb"; then
    tap_change=false
  else
    old=$(sed -n 's/^  version "\([0-9.]*\)"$/\1/p' "$work/old.rb")
    [[ $old =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail 'Unrecognized Homebrew formula'
    jq -ne --arg old "$old" --arg new "$version" \
      'def parts: split(".") | map(tonumber); ($old|parts) < ($new|parts)' >/dev/null ||
      fail 'Refusing to replace the same or a newer Homebrew version'
    tap_args=(-f "sha=$blob")
  fi
fi

has_pages=$(gh api "repos/$repo" --jq .has_pages)
if [[ $has_pages == true ]]; then
  gh api "repos/$repo/pages" | jq -e '
    .build_type == "legacy" and .source.branch == "gh-pages" and .source.path == "/"
    and .html_url == "https://realkarych.github.io/kora/"
  ' >/dev/null || fail 'Kora already uses a different Pages source or domain'
fi

remote=$(git remote get-url --push origin)
case "${remote%.git}" in
  "https://github.com/$repo"|"git@github.com:$repo"|"ssh://git@github.com/$repo") ;;
  *) fail 'Expected realkarych/kora on GitHub as origin' ;;
esac
site="$work/site"
git init --quiet -b gh-pages "$site"
pages_git() {
  git -C "$site" "$@"
}
pages_git remote add origin "$remote"
pages_branch=$(pages_git ls-remote --heads origin refs/heads/gh-pages)
if [[ -n $pages_branch ]]; then
  pages_git fetch --depth=1 origin gh-pages
  pages_git reset --mixed FETCH_HEAD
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
touch "$site/.nojekyll"
mv "$apt" "$site/apt"
pages_git add .nojekyll apt
pages_change=true
if pages_git diff --cached --quiet; then
  pages_change=false
else
  pages_git commit -qm "Publish Kora $tag for APT"
fi

gh api --paginate "repos/$repo/releases?per_page=100" | jq -s 'add // []' > "$work/releases"
jq -e --arg tag "$tag" '
  def parts: ltrimstr("v") | split(".") | map(tonumber);
  all(.[] | select(.draft == false and .prerelease == false);
    (.tag_name | parts) <= ($tag | parts))
  and ([.[] | select(.tag_name == $tag)] | length <= 1)
' "$work/releases" >/dev/null || fail 'A newer or conflicting release exists'
marker="Reviewed candidate $review"
fingerprint="APT signing key $(printf '%s' "$KORA_APT_FINGERPRINT" | tr 'a-f' 'A-F')"
existing=$(jq -r --arg tag "$tag" '.[] | select(.tag_name == $tag) | .id' "$work/releases")
check_tag() {
  ref=$(git ls-remote --refs origin "refs/tags/$tag")
  if [[ -n $ref ]]; then
    [[ ${ref%%[[:space:]]*} == "$sha" ]] || fail 'The tag points to another revision'
  elif [[ $1 == published ]]; then
    fail 'The published tag is missing'
  fi
}
check_tag draft
if [[ -z $existing ]]; then
  gh release create "$tag" --repo "$repo" --draft --target "$sha" --title "Kora $version" \
    --generate-notes --notes "[Install Kora](https://github.com/$repo/blob/$tag/design/releases.md)

$fingerprint

$marker"
fi

release_snapshot() {
  gh release view "$tag" --repo "$repo" --json tagName,targetCommitish,isDraft,isPrerelease,assets,body > "$work/release"
  jq -e --arg sha "$sha" --arg tag "$tag" --arg marker "$marker" --arg key "$fingerprint" '
    .tagName == $tag and .targetCommitish == $sha and .isPrerelease == false
    and (.body | split("\n") | map(rtrimstr("\r")) | index($marker) != null and index($key) != null)
  ' "$work/release" >/dev/null || fail 'Release does not match the approved candidate'
}

release_snapshot
draft=$(jq -r .isDraft "$work/release")
for asset in "$assets"/*; do
  name=${asset##*/}
  hash=$(shasum -a 256 < "$asset")
  if jq -e --arg name "$name" 'any(.assets[]; .name == $name)' "$work/release" >/dev/null; then
    jq -e --arg name "$name" --arg hash "sha256:${hash%% *}" '
      any(.assets[]; .name == $name and .state == "uploaded" and .digest == $hash)
    ' "$work/release" >/dev/null || fail "Unexpected bytes for $name"
  else
    [[ $draft == true ]] || fail "Missing published asset $name"
    gh release upload "$tag" --repo "$repo" "$asset"
  fi
  printf 'sha256:%s  %s\n' "${hash%% *}" "$name" >> "$work/expected"
done
release_snapshot
jq -r '.assets[] | select(.state == "uploaded") | "\(.digest)  \(.name)"' "$work/release" |
  LC_ALL=C sort > "$work/actual"
LC_ALL=C sort "$work/expected" | cmp - "$work/actual"
jq -e '.assets | length == 7' "$work/release" >/dev/null
if [[ $draft == true ]]; then
  check_tag draft
  gh release edit "$tag" --repo "$repo" --draft=false --latest
fi
check_tag published
if [[ $tap_change == true ]]; then
  gh api --method PUT "$tap_api/kora.rb" -f "message=Kora $version" \
    -f "content=$(base64 < "$work/kora.rb" | tr -d '\n')" -f branch=master ${tap_args[@]+"${tap_args[@]}"} \
    --jq .content.sha | grep -Fx "$(git hash-object "$work/kora.rb")"
fi
if [[ $pages_change == true ]]; then
  pages_git push origin HEAD:gh-pages
fi
if [[ $has_pages == false ]]; then
  gh api -X POST "repos/$repo/pages" -f 'source[branch]=gh-pages' -f 'source[path]=/' --silent
fi
echo "Published $tag. Waiting for the signed Pages index."
base=https://realkarych.github.io/kora/apt
for file in dists/stable/InRelease kora.asc; do
  for attempt in {1..30}; do
    if curl -qfsS --max-time 20 "$base/$file?v=$version&attempt=$attempt" -o "$work/published" &&
      cmp -s "$work/published" "$site/apt/$file"; then
      break
    fi
    [[ $attempt != 30 ]] || fail "Pages has not served the reviewed $file yet"
    sleep 10
  done
done
echo "Verified Kora $tag on GitHub Releases, Homebrew and APT."
