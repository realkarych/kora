#!/usr/bin/env bash
set -euo pipefail
umask 022

[[ $# == 2 ]] || { echo "usage: $0 OUTPUT_DIRECTORY TAG" >&2; exit 64; }
mkdir -p "$1"
out=$(cd "$1" && pwd -P)
cd "$(dirname "$0")/../.."
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
UV_PYTHON=$(cat .python-version)
export UV_PYTHON
uv run --no-project python -m scripts.release.sdk "$work/sdk" "$2"
uv export --locked --only-group build --no-emit-project -o "$work/build.txt" >/dev/null
uv build "$work/sdk" --out-dir "$work/dist" \
  --build-constraints "$work/build.txt" --require-hashes
uv publish --dry-run --trusted-publishing never "$work/dist/"*
uv export --locked --no-dev --no-emit-project -o "$work/runtime.txt" >/dev/null
uv venv "$work/venv"
python="$work/venv/bin/python"
wheel="$work/dist/kora_ai-${2#v}-py3-none-any.whl"
hash=$(shasum -a 256 < "$wheel")
printf '%s --hash=sha256:%s\n' "$wheel" "${hash%% *}" > "$work/sdk.txt"
uv pip install --python "$python" --only-binary :all: --require-hashes \
  -c "$work/runtime.txt" -r "$work/sdk.txt"
uv pip check --python "$python"
"$python" -I scripts/release/check_sdk.py "${2#v}"
cp "$wheel" "$work/dist/kora_ai-${2#v}.tar.gz" "$out/"
