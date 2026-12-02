#!/usr/bin/env bash
set -euo pipefail

[[ $# == 1 && $1 == frontend ]]

revision=$(cat tests/db/predecessor_revision.txt)
[[ $revision =~ ^[0-9a-f]{40}$ ]]

if ! type=$(git cat-file -t "$revision" 2>/dev/null) || [[ $type != commit ]]; then
  git fetch --no-tags --depth=1 --no-write-fetch-head https://github.com/realkarych/kora.git "$revision"
fi
test "$(git cat-file -t "$revision")" = commit

scratch=$(mktemp -d "${RUNNER_TEMP:?}/kora-run-event-predecessor.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
git archive "$revision" web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml |
  tar -xf - -C "$scratch"

current_package_manager=$(node -p 'require(process.argv[1]).packageManager' "$PWD/web/package.json")
previous_package_manager=$(node -p 'require(process.argv[1]).packageManager' "$scratch/web/package.json")
[[ $current_package_manager =~ ^pnpm@[0-9]+\.[0-9]+\.[0-9]+$ ]]
[[ $previous_package_manager == "$current_package_manager" ]]
pnpm_bin=$(command -v pnpm)
[[ $pnpm_bin == /* && $("$pnpm_bin" --version) == "${current_package_manager#pnpm@}" ]]

store=$("$pnpm_bin" --dir web store path --silent)
predecessor_store=$("$pnpm_bin" --dir "$scratch/web" store path --silent)
cache=$("$pnpm_bin" --dir web config get cache-dir)
predecessor_cache=$("$pnpm_bin" --dir "$scratch/web" config get cache-dir)
[[ $store == /* && $store == "$predecessor_store" && $cache == "$predecessor_cache" ]]

"$pnpm_bin" --dir web install --frozen-lockfile --ignore-scripts --ignore-pnpmfile
"$pnpm_bin" --dir "$scratch/web" install --frozen-lockfile --ignore-scripts --ignore-pnpmfile
