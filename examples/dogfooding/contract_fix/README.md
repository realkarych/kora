# Prepare a small Kora contract repair

Use [#2393](https://github.com/realkarych/kora/issues/2393),
[#2019](https://github.com/realkarych/kora/issues/2019) and
[#2034](https://github.com/realkarych/kora/issues/2034) as backlog references.
This [graph](graph.py) narrows the exercise to restoring the documented runs
list behavior across HTTP, OpenAPI, CLI and MCP. Pick **one** existing file
from the graph's `Task.file` list and a discrepancy covered by the selected
tests. Escalate new public behavior, authorization changes and multi-file
repairs. The sample correction below is illustrative.

## Prepare the attempt

Use a trusted [Personal Codex setup](../../../docs/src/content/docs/coding.md).
The agent and Python modules have local user permissions. Git worktrees share
metadata. Use a trusted checkout without push credentials, review the pinned
revision and avoid sensitive inputs. The trigger spends quota. The graph
has no publication or merge step.

From the checkout containing this pack, register a Kora repository with the
matching commit and start a separate Personal service. Leave `KORA_URL` and
`KORA_TOKEN` unset. For a later base, change both the graph's literal `rev`
and the registration, restart the service and deploy the new version.

```sh
umask 077
project="$HOME/src/kora"
base=f4c5bf40b27fe7e8139aa68e96f01027e7627d45
export KORA_STATE_DIR="$HOME/.local/share/kora/dogfooding"
export KORA_WORKTREES_DIR="$HOME/src/worktrees"
export KORA_REPOSITORIES=$(python3 -c 'import json,sys; print(json.dumps({"kora":{"path":sys.argv[1],"rev":sys.argv[2]}}))' "$project" "$base")
kora up --port 0
example=examples/dogfooding/contract_fix
version=$(kora deploy "$example/graph.py" --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["graph_version_id"])')
kora extensions install "$version" check "$example/check.py"
kora trigger kora_contract_fix --graph-version "$version" --json \
  --param 'issue=2393' --param 'file="src/kora/cli/run_list.py"' \
  --param 'correction="Check that the CLI forwards the documented status filter unchanged. Repair only a confirmed omission."'
```

## Verify the saved patch

Set `run` to the receipt's run ID. Wait for `verification` to report
`node.waiting` in `kora events "$run" --json`. Set `attempt` to the
`prepare` attempt ID, including `att_`. Inspect the worktree and adjacent
patch before running any project code. For a refusal, empty patch, unsafe
change or missing evidence, stop with `kora cancel "$run"` and log the time.

```sh
tree="$KORA_WORKTREES_DIR/$(basename "$project")/kora-${attempt#att_}"
git -C "$tree" status --short
git -C "$tree" diff HEAD --
shasum -a 256 "$tree.patch"
```

After inspection, prepare the development tools there. Run the trusted
[collector](verify.sh) from the original checkout. It compares Git's diff
to the saved patch before and after Ruff, formatting, Pyright and the SQLite
parity and run-list tests. It sends diagnostics to stderr and writes the
patch and exit statuses to stdout. Keep the evidence private. A completed
collection may contain failed checks.

```sh
(cd "$tree" && uv sync --locked --all-extras --group build) &&
  evidence=$(mktemp) &&
  "$example/verify.sh" "$tree" "$base" > "$evidence" &&
  kora runs signal "$run" verification checked --json < "$evidence"
kora events "$run" --json
```

The [pinned step](check.py) compares the patch SHA-256 to the proposal,
requires one regular file with at most 60 added and deleted lines, checks
the exact pytest targets and requires four zero exits. Keep patches within
8 KiB and the whole encoded signal within 16 KiB. A `blocked` result states
the reason. Operator evidence is trusted input. The graph cannot authenticate
who ran the commands.

## Record human review

Only a passing patch reaches `human_review`. When that node is waiting, have
another maintainer inspect the same digest, patch, contract and check output.
Record their decision using `reject` or `recommend`. Each wait expires after
24 hours.

```sh
printf '%s' '{"decision":"reject"}' | kora runs signal "$run" human_review reviewed --json
kora result "$run" --wait --json
```

A Personal signal records a recommendation. It grants no Team Inbox approval
or merge authority. Keep the patch local and follow the repository's normal
review and verification rules for any PR. Charge all active time to the
[ledger](../README.md), including rejected work and later corrections.
