#!/bin/sh
set -eu

refuse_graph_source() {
    echo "Expected a full local commit ID and a regular Python file of at most 64 KiB." >&2
    exit 1
}

[ "$#" -eq 2 ] || refuse_graph_source
commit=$1
path=$2
case "$commit" in
    ''|*[!0123456789abcdef]*) refuse_graph_source ;;
esac
case "$path" in
    /*|./*|../*|*/../*|*/./*|*//*|.py|*/.py) refuse_graph_source ;;
    *.py) ;;
    *) refuse_graph_source ;;
esac

export GIT_NO_REPLACE_OBJECTS=1 GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL=
resolved=$(git rev-parse --verify --quiet "$commit^{commit}") || refuse_graph_source
[ "$resolved" = "$commit" ] || refuse_graph_source
mode=$(git --literal-pathspecs ls-tree --full-tree --format='%(objectmode)' "$commit" -- "$path")
case "$mode" in
    100644|100755) ;;
    *) refuse_graph_source ;;
esac
size=$(git cat-file -s "$commit:$path")
[ "$size" -le 65536 ] || refuse_graph_source
git cat-file blob "$commit:$path"
