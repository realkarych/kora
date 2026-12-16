#!/bin/sh
set -eu
umask 077
if [ "$#" -ne 1 ] || [ -z "$1" ]; then
    echo 'Usage: scripts/install_personal.sh NEW_PREFIX' >&2
    exit 2
fi
case "$1" in
    /*) prefix=$1 ;;
    *) prefix=$PWD/$1 ;;
esac
mkdir -p "$(dirname "$prefix")"
mkdir -m 700 "$prefix"
prefix=$(CDPATH= cd -P "$prefix" && pwd -P)
CDPATH= cd -P "$(dirname "$0")/.."
export UV_PROJECT_ENVIRONMENT="$prefix"
uv sync --locked --extra serve --extra mcp --no-dev --no-install-project --link-mode copy
release=$prefix/kora-release
mkdir -m 700 "$release"
uv build --wheel --out-dir "$release"
set -- "$release"/kora-*.whl
[ "$#" -eq 1 ] && [ -f "$1" ] || exit 1
uv pip install --python "$prefix/bin/python" --no-deps --link-mode copy "$1"
mv "$1" "$release/kora.whl"
chmod 600 "$release/kora.whl"
"$prefix/bin/python" -I -B scripts/install_personal.py
