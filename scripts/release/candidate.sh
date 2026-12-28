#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() {
  echo "$1" >&2
  exit 1
}

repo=realkarych/kora
[[ $GITHUB_REPOSITORY == "$repo" && $GITHUB_REF == refs/heads/master &&
   $GITHUB_EVENT_NAME == workflow_run && $(git rev-parse HEAD) == "$GITHUB_SHA" ]] ||
  fail 'Publication requires the trusted master workflow'
run=$(jq -er '.workflow_run.id' "$GITHUB_EVENT_PATH")
attempt=$(jq -er '.workflow_run.run_attempt' "$GITHUB_EVENT_PATH")
sha=$(jq -er '.workflow_run.head_sha' "$GITHUB_EVENT_PATH")
[[ $run =~ ^[1-9][0-9]*$ && $attempt =~ ^[1-9][0-9]*$ && $sha =~ ^[a-f0-9]{40}$ ]]
git merge-base --is-ancestor "$sha" HEAD || fail 'The release is outside master'
run_tag=$(gh api "repos/$repo/actions/runs/$run" |
  jq -er --arg repo "$repo" --arg sha "$sha" --argjson attempt "$attempt" '
    select(.event == "release" and .path == ".github/workflows/packages.yml"
    and .head_repository.full_name == $repo and .head_sha == $sha
    and .run_attempt == $attempt and .status == "completed" and .conclusion == "success"
    and (.actor.login == "realkarych" or .actor.login == "klukashka")) | .head_branch
  ') || fail 'Expected the successful owner-initiated package build'

prefix="kora-$sha-$attempt-"
artifact=$(gh api "repos/$repo/actions/runs/$run/artifacts?per_page=100" |
  jq -ce --arg prefix "$prefix" '
    [.artifacts[] | select(.name | startswith($prefix))]
    | select(length == 1) | .[0] | select(.expired == false)
  ') || fail 'Expected exactly one unexpired release candidate'
name=$(jq -r .name <<< "$artifact")
id=$(jq -r .id <<< "$artifact")
digest=$(jq -r .digest <<< "$artifact")
[[ $id =~ ^[1-9][0-9]*$ && $digest =~ ^sha256:[0-9a-f]{64}$ ]]
suffix=${name#"$prefix"}
release=${suffix%%-*}
tag=${suffix#*-}
[[ $release =~ ^[1-9][0-9]*$ && $name == "$prefix$release-$tag" ]]
[[ $tag == "$run_tag" ]] || fail 'The candidate tag differs from the release build'
version=$(python3 -I scripts/release/version.py tag "$tag")
review="$run/$attempt/$name/$id/$digest"
git fetch --quiet --no-tags origin "refs/tags/$tag"
[[ $(git rev-parse 'FETCH_HEAD^{commit}') == "$sha" ]] || fail 'Tag moved after the build'
gh api "repos/$repo/releases/$release" |
  jq -e --arg tag "$tag" --arg sha "$sha" --arg review "$review" '
    .tag_name == $tag and .draft == false and .immutable == false
    and (.target_commitish == "master" or .target_commitish == $sha)
    and (.author.login == "realkarych" or .author.login == "klukashka")
    and (.prerelease == true or ((.body // "") | contains($review)))
  ' >/dev/null || fail 'Expected the original GitHub pre-release'

if [[ $1 == review ]]; then
  printf 'tag=%s\nreview=%s\n' "$tag" "$review" >> "$GITHUB_OUTPUT"
  {
    echo "## [Publish Kora $tag](https://github.com/$repo/releases/tag/$tag)"
    echo
    echo "Commit [$sha](https://github.com/$repo/commit/$sha)"
    echo
    echo "[Packages](https://github.com/$repo/actions/runs/$run/artifacts/$id) from [build $run, attempt $attempt](https://github.com/$repo/actions/runs/$run/attempts/$attempt)"
    echo
    echo "$digest"
    echo
    echo "Approve kora-release to upload the archives and Debian packages, mark this release Latest and update Homebrew and APT. Then approve kora-release for the Python SDK on PyPI."
  } >> "$GITHUB_STEP_SUMMARY"
  exit
fi
[[ ( $1 == download || $1 == pypi ) && $review == "$APPROVED" ]] || fail 'The approved build changed'

if [[ $1 == pypi ]]; then
  [[ $(gh api "repos/$repo/releases/latest" --jq .id) == "$release" ]] ||
    fail 'Expected the approved release to be Latest'
fi

work=$RUNNER_TEMP/kora-release
mkdir "$work"
gh api "repos/$repo/actions/artifacts/$id/zip" > "$work/candidate.zip"
candidate="$work/candidate"
python3 -I scripts/release/version.py unpack "$work/candidate.zip" "$digest" "$candidate" "$sha" "$tag"
scripts/release/brew.sh "$version" "$candidate/assets" > "$work/kora.rb"
cmp "$work/kora.rb" "$candidate/kora.rb"
printf '%s\n' "$release" > "$work/release-id"
printf '%s\n' "$tag" > "$work/tag"
printf '%s\n' "$review" > "$work/review"
