#!/usr/bin/env bash
set -euo pipefail

[[ $# == 2 ]]
case "$1" in
  historical) revision_file=tests/db/predecessor_revision.txt ;;
  catalog) revision_file=tests/db/catalog_predecessor_revision.txt ;;
  *) exit 1 ;;
esac
scratch=$2
[[ -d $scratch && -O $scratch && ! -L $scratch ]]

revision=$(cat "$revision_file")
[[ $revision =~ ^[0-9a-f]{40}$ ]]

if ! type=$(git cat-file -t "$revision" 2>/dev/null) || [[ $type != commit ]]; then
  git fetch --no-tags --depth=1 --no-write-fetch-head https://github.com/realkarych/kora.git "$revision"
fi
test "$(git cat-file -t "$revision")" = commit

mkdir -- "$scratch/current" "$scratch/predecessor" "$scratch/store"
cp -- web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml "$scratch/current/"
git archive "$revision" web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml |
  tar -xf - -C "$scratch/predecessor"

current_package_manager=$(node -p 'require(process.argv[1]).packageManager' "$PWD/web/package.json")
previous_package_manager=$(node -p 'require(process.argv[1]).packageManager' "$scratch/predecessor/web/package.json")
[[ $current_package_manager =~ ^pnpm@[0-9]+\.[0-9]+\.[0-9]+$ ]]
[[ $previous_package_manager == "$current_package_manager" ]]
pnpm_bin=$(command -v pnpm)
[[ $pnpm_bin == /* && $("$pnpm_bin" --version) == "${current_package_manager#pnpm@}" ]]

store=$("$pnpm_bin" --dir web store path --silent)
[[ $store == /* && ${store##*/} =~ ^v[0-9]+$ && -d $store && -O $store && ! -L $store ]]
[[ -d $store/files && ! -L $store/files && -f $store/index.db && ! -L $store/index.db ]]
foreign=$(find "$store/files" ! -type d ! -type f -print -quit)
[[ -z $foreign ]]
mkdir -- "$scratch/store/${store##*/}"
cp -pR -- "$store/files" "$store/index.db" "$scratch/store/${store##*/}/"
export PNPM_CONFIG_STORE_DIR="$scratch/store"

current_store=$("$pnpm_bin" --dir "$scratch/current" store path --silent)
predecessor_store=$("$pnpm_bin" --dir "$scratch/predecessor/web" store path --silent)
current_cache=$("$pnpm_bin" --dir "$scratch/current" config get cache-dir)
predecessor_cache=$("$pnpm_bin" --dir "$scratch/predecessor/web" config get cache-dir)
[[ $current_store == "$scratch/store/${store##*/}" && $current_store == "$predecessor_store" &&
  $current_cache == "$predecessor_cache" ]]

"$pnpm_bin" --dir "$scratch/current" install --frozen-lockfile --ignore-scripts --ignore-pnpmfile
"$pnpm_bin" --dir "$scratch/predecessor/web" install --frozen-lockfile --ignore-scripts --ignore-pnpmfile
