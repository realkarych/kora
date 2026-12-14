set -euo pipefail

require_checkout() {
  local input
  test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
  git diff --exit-code HEAD -- web/.node-version web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml
  for input in .node-version package.json pnpm-lock.yaml pnpm-workspace.yaml; do
    test -f "web/$input" && test ! -L "web/$input"
  done
}

set_pnpm_paths() {
  export pnpm_config_store_dir="$1/store"
  export pnpm_config_cache_dir="$1/cache"
}

require_checkout
KORA_FRONTEND_NODE="$(node --version)"
KORA_FRONTEND_PNPM="$(pnpm --version)"
export KORA_FRONTEND_NODE KORA_FRONTEND_PNPM
case "$*" in
  prepare)
    location="${RUNNER_TEMP:?}/kora-macos-storage"
    mkdir -m 700 -- "$location"
    set_pnpm_paths "$location/prepared"
    pnpm --dir web install --frozen-lockfile
    require_checkout
    python3 scripts/ci/macos_storage_frontend.py prepare "$location"
    ;;
  consume)
    location="${RUNNER_TEMP:?}/kora-macos-storage-dependencies"
    payload="$RUNNER_TEMP/kora-macos-storage-download/frontend.tar.gz"
    python3 scripts/ci/macos_storage_frontend.py consume "$payload" "$location"
    set_pnpm_paths "$location"
    pnpm --dir web install --offline --frozen-lockfile
    require_checkout
    {
      printf 'pnpm_config_store_dir=%s\n' "$pnpm_config_store_dir"
      printf 'pnpm_config_cache_dir=%s\n' "$pnpm_config_cache_dir"
    } >> "$GITHUB_ENV"
    ;;
  *) exit 2 ;;
esac
