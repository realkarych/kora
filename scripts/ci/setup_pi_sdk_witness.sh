set -euo pipefail
umask 077
started=$SECONDS

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
if [[ ${1:-} == changed-test && $# == 1 ]]; then
  status=0
  git -C "$repo" diff --quiet --no-ext-diff --no-textconv --diff-filter=AMR HEAD^1 HEAD -- \
    tests/plugins/runtime/local/test_pi_native_launch.py \
    tests/plugins/runtime/local/test_pi_native_tools.py \
    tests/plugins/runtime/local/test_pi_installed_read.py \
    tests/plugins/runtime/local/test_pi_installed_sequence.py \
    tests/plugins/runtime/local/test_pi_installed_suite.py || status=$?
  case $status in
    0) exit 0 ;;
    1) ;;
    *) exit "$status" ;;
  esac
elif [[ ${1:-} == launcher && $# == 1 ]]; then
  [[ -n ${KORA_LAUNCHER_SDK:?} ]]
else
  [[ $# == 0 ]]
fi

case "$(uname -s):$(uname -m)" in
  Linux:x86_64) platform=linux-x64 ;;
  Darwin:arm64) platform=darwin-arm64 ;;
  *) exit 1 ;;
esac

export RUNNER_TEMP="$(cd -- "${RUNNER_TEMP:?}" && pwd -P)"
[[ $RUNNER_TEMP != "$repo" && $RUNNER_TEMP != "$repo/"* && -O $RUNNER_TEMP ]]
if [[ ${1:-} == launcher ]]; then
  stages="$KORA_LAUNCHER_SDK"
  [[ $stages == "$RUNNER_TEMP"/kora-pi-sdk.* && -O $stages && ! -L $stages ]]
  [[ $(cd -- "$stages" && pwd -P) == "$stages" ]]
else
  stages=$(mktemp -d "$RUNNER_TEMP/kora-pi-sdk.XXXXXXXX")
  trap 'rm -rf -- "$stages"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
fi

node_archive=$(python3 "$repo/scripts/ci/acquire.py" fetch \
  "$RUNNER_TEMP/kora-acquisitions" "node-24.22.0-$platform")
pnpm_archive=$(python3 "$repo/scripts/ci/acquire.py" fetch \
  "$RUNNER_TEMP/kora-acquisitions" "pnpm-12.14.0-$platform")
stage="$stages/ordinary"
witness="$stages/mcp-witness"
build="$stages/build"
bridge="$stage/installed/bridge"
node="$stage/installed/node"
mkdir -p -- "$build/home" "$build/bridge" "$bridge"

node_member="node-v24.22.0-$platform/bin/node"
tar -xOzf "$node_archive" "$node_member" > "$node"
tar -xOzf "$node_archive" "$node_member" | cmp -s -- "$node" -
tar --no-same-owner --no-same-permissions -xzf "$pnpm_archive" -C "$build"
tar -xOzf "$pnpm_archive" pnpm | cmp -s -- "$build/pnpm" -
chmod 700 "$node" "$build/pnpm"

private_env=(env -i "PATH=/usr/bin:/bin" "HOME=$build/home" "TMPDIR=$build/home" "CI=true")
[[ $("${private_env[@]}" "$node" --version) == v24.22.0 ]]
[[ $("${private_env[@]}" "$build/pnpm" --version) == 12.14.0 ]]

source="$repo/src/kora/plugins/harness/pi/bridge"
[[ $(cd -- "$source" && pwd -P) == "$source" ]]
for name in package.json pnpm-lock.yaml tsconfig.json bridge.ts standard_entry.ts mcp_witness_entry.ts; do
  [[ -f $source/$name && ! -L $source/$name ]]
  cp -- "$source/$name" "$build/bridge/"
done

install=(RAYON_NUM_THREADS=1 "$build/pnpm" install --frozen-lockfile --ignore-scripts --ignore-pnpmfile
  --ignore-workspace
  '--config.overrides={"@earendil-works/pi-coding-agent@1.6.1>cross-spawn":"7.1.1","@earendil-works/pi-coding-agent@1.6.1>minimatch":"11.0.10","@earendil-works/pi-mcp@1.6.1>cross-spawn":"7.1.1"}'
  --registry=https://registry.npmjs.org/ --store-dir="$build/store"
  --config.manage-package-manager-versions=false --config.package-import-method=copy
  --config.node-linker=hoisted --config.bin-links=false)
(
  cd -- "$build/bridge"
  python3 "$repo/scripts/ci/acquire.py" run 75 -- "${private_env[@]}" "${install[@]}" >&2
  python3 "$repo/scripts/ci/acquire.py" run 40 -- "${private_env[@]}" "$node" \
    node_modules/typescript/bin/tsc --project tsconfig.json >&2
)
cp -- "$source/package.json" "$source/pnpm-lock.yaml" "$bridge/"
(
  cd -- "$bridge"
  python3 "$repo/scripts/ci/acquire.py" run 40 -- "${private_env[@]}" "${install[@]}" --offline --prod >&2
)
cmp -s -- "$source/pnpm-lock.yaml" "$bridge/pnpm-lock.yaml"
rm -- "$bridge/pnpm-lock.yaml"
rm -rf -- "$bridge/node_modules/.bin"
mkdir -- "$bridge/dist"
cp -- "$build/bridge/dist/bridge.js" "$bridge/dist/"
mkdir -- "$witness"
cp -R -P -- "$stage/installed" "$witness/"
cp -- "$build/bridge/dist/standard_entry.js" "$bridge/dist/"
cp -- "$build/bridge/dist/mcp_witness_entry.js" "$witness/installed/bridge/dist/"
peer="$repo/tests/plugins/runtime/local/mcp_witness_peer.py"
[[ -f $peer && ! -L $peer ]]
mkdir -- "$witness/installed/fixture"
cp -- "$peer" "$witness/installed/fixture/"
rm -rf -- "$build"

python3 -I "$repo/scripts/ci/pi_sdk_manifest.py" --emit-sha256 "$stage" > "$stages/ordinary-manifest.sha256"
witness_sha256=$(python3 -I "$repo/scripts/ci/pi_sdk_manifest.py" --emit-sha256 "$witness")
if [[ -n ${GITHUB_ENV:-} ]]; then
  printf 'KORA_PI_SDK_STAGE=%s\n' "$stage" >> "$GITHUB_ENV"
  printf 'KORA_PI_MCP_WITNESS_MANIFEST_SHA256=%s\n' "$witness_sha256" >> "$GITHUB_ENV"
fi
trap - EXIT INT TERM
printf 'Pi SDK staging elapsed seconds: %s\n' "$((SECONDS - started))" >&2
printf '%s\n' "$stage"
