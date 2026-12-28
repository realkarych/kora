#!/bin/bash
set -euo pipefail

tree=${1:?expected absolute attempt worktree}
base=${2:?expected pinned commit}
[[ "$tree" == /*/kora-* && -f "$tree/.git" && -f "$tree.patch" ]]
cd "$tree"
snapshot=$(mktemp)
trap 'rm -f "$snapshot"' EXIT

check_tree() {
    [[ $(git rev-parse HEAD) == "$base" ]]
    git ls-files --others --exclude-standard > "$snapshot"
    [[ ! -s "$snapshot" ]]
    git diff --src-prefix=a/ --dst-prefix=b/ --binary --no-color --no-textconv --no-ext-diff HEAD -- > "$snapshot"
    cmp "$snapshot" "$tree.patch" >&2
    [[ -s "$snapshot" && $(wc -c < "$snapshot") -le 8192 ]]
}

check_tree
case "$(git diff --name-only HEAD --)" in
    src/kora/api/run_list_route.py|src/kora/cli/run_list.py|src/kora/mcp/operating.py|src/kora/client/transport.py) ;;
    *) exit 2 ;;
esac
ruff=0
formatting=0
pyright=0
pytest=0
uv run --no-sync ruff check --ignore-noqa . >&2 || ruff=$?
uv run --no-sync ruff format --check . >&2 || formatting=$?
NODE_OPTIONS=--max-old-space-size=6144 uv run --no-sync pyright >&2 || pyright=$?
targets=(tests/api/test_parity.py tests/api/test_run_list.py)
KORA_TEST_DATABASES=sqlite uv run --no-sync pytest -q "${targets[@]}" >&2 || pytest=$?
check_tree
python3 -I -S -B - "$snapshot" "${targets[*]}" "$ruff" "$formatting" "$pyright" "$pytest" <<'PY'
import json
import sys
from pathlib import Path

_, path, targets, *codes = sys.argv
names = ("ruff", "formatting", "pyright", "pytest")
result = dict(zip(names, map(int, codes), strict=True))
json.dump(dict(result, patch=Path(path).read_bytes().decode(), targets=targets), sys.stdout)
PY
