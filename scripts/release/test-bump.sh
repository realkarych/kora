#!/usr/bin/env bash
set -euo pipefail

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
work=$(cd "$work" && pwd -P)
export UV_PYTHON UV_PYTHON_DOWNLOADS=never
UV_PYTHON=$(uv python find '>=3.11')
export HOME="$work" GIT_CONFIG_NOSYSTEM=1 GIT_ALLOW_PROTOCOL=file
git config --global user.name 'Kora test'
git config --global user.email 'test@example.invalid'
mkdir "$work/source"
tar -cf - .python-version pyproject.toml uv.lock web/package.json \
  tests/fixtures/provider_tooling/project.toml scripts/ci/acquire.py scripts/release.sh scripts/release/version.py |
  tar -xf - -C "$work/source"
cd "$work/source"
git init -q -b master
git add .
git commit -qm 'Initial version'
git clone -q --bare . "$work/remote.git"
git remote add origin "$work/remote.git"
version=$("$UV_PYTHON" -I scripts/release/version.py check)
IFS=. read -r major minor patch <<< "$version"
base=$(git rev-parse HEAD)

if scripts/release.sh live 2>"$work/refused"; then exit 1; fi
grep -F 'to opt in' "$work/refused"
if CI=true scripts/release.sh live --use-subscription 2>"$work/refused"; then exit 1; fi
grep -F 'outside CI' "$work/refused"

for part in patch minor major; do
  case $part in
    patch) next=$major.$minor.$((patch + 1)) ;;
    minor) next=$major.$((minor + 1)).0 ;;
    major) next=$((major + 1)).0.0 ;;
  esac
  scripts/release.sh bump "$part" --local
  (
    cd "$HOME/src/worktrees/kora/release-$next"
    [[ $("$UV_PYTHON" -I scripts/release/version.py check) == "$next" ]]
    [[ $(git rev-parse HEAD^) == "$base" && -z $(git status --porcelain) ]]
    [[ $(git diff --name-only HEAD^ HEAD) == $'pyproject.toml\ntests/fixtures/provider_tooling/project.toml\nuv.lock\nweb/package.json' ]]
  )
done

[[ $(git rev-parse HEAD) == "$base" && -z $(git status --porcelain) ]]
[[ $(git ls-remote --refs origin) == "$base"$'\trefs/heads/master' ]]
