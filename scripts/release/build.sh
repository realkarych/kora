#!/usr/bin/env bash
set -euo pipefail
umask 022

[[ $# == 2 ]] || { echo "usage: $0 OUTPUT_DIRECTORY TAG" >&2; exit 64; }
tag=$2
mkdir -p "$1"
out=$(cd "$1" && pwd -P)
cd "$(dirname "$0")/../.."
case "$(uname -s)" in
  Darwin) system=darwin; vendor=apple-darwin ;;
  Linux) system=linux; vendor=unknown-linux-gnu ;;
  *) echo "Expected macOS or glibc Linux" >&2; exit 1 ;;
esac
case "$(uname -m)" in
  x86_64) arch=amd64; cpu=x86_64; node=x64 ;;
  arm64|aarch64) arch=arm64; cpu=aarch64; node=arm64 ;;
  *) echo "Expected an x86_64 or arm64 host" >&2; exit 1 ;;
esac
target=$cpu-$vendor
platform=$system-$node
work=$(mktemp -d "$out/.build.XXXXXXXX")
trap 'rm -r "$work"' EXIT
export RUNNER_TEMP=${RUNNER_TEMP:-$work}
fetch() {
  python3 scripts/ci/acquire.py fetch "$RUNNER_TEMP/kora-acquisitions" "$1"
}

node_version=$(cat web/.node-version)
python_version=$(cat .python-version)
node_archive=$(fetch "node-$node_version-$platform")
pnpm_archive=$(fetch "pnpm-12.29.0-$platform")
uv_archive=$(fetch "uv-0.13.15-$target")
python_archive=$(fetch "cpython-$python_version-$target")
mkdir "$work/tools"
tar -xOzf "$node_archive" "node-v$node_version-$platform/bin/node" > "$work/tools/node"
tar -xOzf "$pnpm_archive" pnpm > "$work/tools/pnpm"
tar -xOzf "$uv_archive" "uv-$target/uv" > "$work/tools/uv"
chmod 755 "$work"/tools/*
export PATH="$work/tools:$PATH"
[[ "$(node --version)" == "v$node_version" && "$(pnpm --version)" == 12.29.0 ]]
[[ "$(uv --version)" == "uv 0.13.15 "* ]]

tar --no-same-owner --no-same-permissions -xzf "$python_archive" \
  -C "$work" --exclude='python/lib/python3.11/site-packages' \
  python/bin/python3.11 python/lib python/include
python="$work/python/bin/python3.11"
export UV_PYTHON="$python" UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
[[ "$("$python" -I -B --version)" == "Python $python_version" ]]
versions=("$python" -I -B scripts/release/version.py)
version=$("${versions[@]}" tag "$tag")
previous=$("${versions[@]}" check)
if [[ $version != "$previous" ]]; then
  cp uv.lock "$work/original.lock"
  uv version --no-sync "$version"
  [[ $("${versions[@]}" sync "$previous" "$tag" "$work/original.lock") == "$version" ]]
fi
[[ $(uv version --short) == "$version" ]]
name=kora-$version-$system-$arch
[[ ! -e "$out/$name.tar.gz" ]] || { echo "Asset already exists" >&2; exit 1; }

uv export --locked --only-group build --no-emit-project -o "$work/build.txt" >/dev/null
uv build --wheel --python "$python" --out-dir "$work/wheels" \
  --build-constraints "$work/build.txt" --require-hashes
extras=(--extra serve --extra postgres --extra s3)
if [[ "$system-$arch" != darwin-amd64 ]]; then
  extras+=(--extra mcp --extra team --extra github-app)
fi
uv export --locked --no-dev --no-emit-project "${extras[@]}" -o "$work/deps.txt" >/dev/null
site="$work/python/lib/python3.11/site-packages"
install=(uv pip install --python "$python" --target "$site" --no-deps --only-binary :all:)
"${install[@]}" --require-hashes -r "$work/deps.txt"
"${install[@]}" --no-index --find-links "$work/wheels" "kora==$version"
uv pip check --python "$python"
if [[ -d "$site/bin" ]]; then mv "$site/bin" "$work/entrypoints"; fi
mv "$work/python/include" "$work/headers"
if [[ "$system-$arch" == darwin-arm64 ]]; then
  chmod 700 "$work/python"
  mkdir -m 700 "$work/python/kora-release"
  install -m 600 "$work"/wheels/kora-*.whl "$work/python/kora-release/kora.whl"
  (umask 077; "$python" -I -B scripts/install_personal.py)
fi

bundle="$work/$name"
mkdir -p "$bundle/bin"
mv "$work/python" "$bundle/runtime"
cp LICENSE "$bundle/"
for program in kora kora-runner; do
  install -m 755 scripts/release/launcher "$bundle/bin/$program"
  ln -s "../../bin/$program" "$bundle/runtime/bin/$program"
done
COPYFILE_DISABLE=1 tar -czf "$work/$name.tar.gz" -C "$work" "$name"
mkdir "$work/moved bundle"
tar -xzf "$work/$name.tar.gz" -C "$work/moved bundle"
moved="$work/moved bundle/$name"
ln -s "$moved/bin/kora" "$work/kora"
[[ "$("$work/kora" --version)" == "kora $version" ]]
[[ "$("$moved/runtime/bin/kora" --version)" == "kora $version" ]]
[[ "$("$moved/bin/kora-runner" --version)" == "kora-runner $version" ]]
(
  home=$(mktemp -d /tmp/kora-home.XXXXXXXX)
  trap 'rm -r "$home"' EXIT
  clean=(env -i HOME="$home" PATH=/usr/bin:/bin "$work/kora")
  "${clean[@]}" demo --json > "$work/demo.json"
  state="$home/.local/share/kora"
  [[ ! -e "$state" ]]
  setup_status=0
  "${clean[@]}" setup 2> "$work/refusal" || setup_status=$?
  if [[ $setup_status != 78 ]]; then
    echo "Expected setup without an agent to exit 78, got $setup_status" >&2
    exit 1
  fi
  grep -F 'Codex executable is missing.' "$work/refusal"
  rmdir "$state/personal/.kora-data" "$state/personal" "$state"
)
"$work/kora" compile examples/feedback/graph.py --format json > "$work/feedback.json"
"$moved/runtime/bin/python3.11" -I -B scripts/release/check_bundle.py "$moved" "$work/feedback.json"
if [[ "$system" == linux ]]; then
  bash scripts/release/deb.sh "$version" "$arch" "$moved" "$out"
fi
mv "$work/$name.tar.gz" "$out/"
