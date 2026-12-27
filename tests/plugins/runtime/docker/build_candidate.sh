#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 || ! -f $1 || ! -f $2 || ! -f $3 ]]; then
    printf '%s\n' 'Usage: build_candidate.sh codex-aarch64-unknown-linux-musl.tar.gz pi-linux-arm64.tar.gz claude-linux-arm64' >&2
    exit 2
fi
root=$(cd -- "$(dirname -- "$0")/../../../.." && pwd -P)
endpoint=${DOCKER_HOST:-unix:///var/run/docker.sock}
if [[ $endpoint != unix:///* ]]; then
    printf '%s\n' 'A local Docker Unix socket is required' >&2
    exit 2
fi
scratch=$(mktemp -d "${TMPDIR:-/tmp}/kora-docker-probe-XXXXXXXXXXXX")
trap 'find "$scratch" -depth -delete' EXIT
cp -- "$1" "$scratch/codex.tar.gz"
cp -- "$2" "$scratch/pi.tar.gz"
cp -- "$3" "$scratch/claude"
(
    cd -- "$scratch"
    sha256sum -c /dev/stdin >&2 <<'HASHES'
822d7addc8c196cb61a6e34a6f5f95bbd8a60932c348784e70d6535582097a04  codex.tar.gz
8a481b3a167f8442813e2263b1f6025a99480ac39b1d02f841b4627a8b2aaaba  pi.tar.gz
2bd4f4e5ed5cb09955b490098f745321cb5491e7ea8c752ba1e3bb010cdadb10  claude
HASHES
)

umask 022
context=$scratch/context
mkdir "$context"
mv "$scratch/claude" "$context/"
tar -xOzf "$scratch/codex.tar.gz" codex-aarch64-unknown-linux-musl > "$context/codex"
tar -xOzf "$scratch/pi.tar.gz" pi/pi > "$context/pi"
git -C "$root" archive HEAD src/kora tests/plugins/harness/claude/scripted_model.py tests/plugins/runtime/docker/candidate.py \
    tests/plugins/runtime/docker/candidate.Dockerfile pyproject.toml uv.lock .python-version |
    tar -xf - -C "$scratch"
mv "$scratch/src/kora" "$context/kora"
mv "$scratch/tests/plugins/runtime/docker/candidate.py" "$context/"
mv "$scratch/tests/plugins/harness/claude/scripted_model.py" "$context/"
mv "$scratch/tests/plugins/runtime/docker/candidate.Dockerfile" "$context/Dockerfile"

local_docker() {
    env -i PATH="$PATH" HOME="$scratch" DOCKER_HOST="$endpoint" docker "$@"
}
base=$(awk '/^FROM / {print $2}' "$context/Dockerfile")
local_docker image inspect "$base" >/dev/null
python=$root/.venv/bin/python
uv export --offline --frozen --no-dev --no-emit-project --project "$scratch" \
    --python "$python" --output-file "$scratch/requirements.txt" >/dev/null
uv pip install --require-hashes --only-binary :all: --link-mode copy \
    --python "$python" --python-platform aarch64-manylinux_2_36 \
    --target "$context/deps" -r "$scratch/requirements.txt" >&2

repo=$(basename "$scratch" | tr '[:upper:]' '[:lower:]')
local_docker build --platform=linux/arm64 --network=none --provenance=false \
    --pull=false --tag "$repo" "$context" >&2
id=$(local_docker image inspect --format '{{.Id}}' "$repo")
[[ $id =~ ^sha256:[a-f0-9]{64}$ ]]
printf '%s@%s\n' "$repo" "$id"
