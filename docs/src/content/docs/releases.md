---
title: "Deploy, pin, and roll back releases"
description: "Deploy graph versions without starting them, pin triggers to an exact version, roll back the default release, and deploy from Git commits."
sidebar: { label: "Releases and rollback" }
---

Suppose you edit the prompt in `$HOME/kora-tutorial/graph.py`, deploy version `2`, and see worse classifications. Separating `deploy`, `trigger`, and `set-default` lets you inspect a version before running it, pin runs to an exact `gv_` ID, and switch future starts back to version `1` immediately.

## Check before publishing

Check the installation where you intend to run the graph. This publishes no version, leaves the default alone and makes no model call. On Team you need the Editor role.

```sh
cd "$HOME/kora-tutorial"
kora preflight graph.py --json
```

Check `installation.valid`. A compatible graph gives exit 0. For an incompatible graph, both text and JSON modes return 1 and include the findings. For example, `installation.errors` may report that the graph requests an unavailable Codex executable.

Next check `operator` (your permission to start runs), `account` (the graph account) and `executor` (the available evidence about the worker). For a new team graph, `requires_publication` means you can check the account after publication. A `registration_only` result confirms only registration. On a personal installation, `personal_unverified` means the check did not exercise the agent. The service checks access again at start.

## Deploy and inspect the active default

From `$HOME/kora-tutorial` with your personal service running (or with `KORA_URL`, `KORA_TOKEN`, and `KORA_NAMESPACE` exported), publish `graph.py` and read its active schema. Deployment compiles Python statically and calls no model.

```sh
cd "$HOME/kora-tutorial"
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora deploy graph.py --json
kora launchable-graphs classify_support --json
```

`kora deploy` also accepts compiled `.json`, `.yaml`, or `.yml` files. Check `graph_version_id`, `number`, and `reused` in the receipt. A new definition or execution contract creates the next version and makes it the default. An existing pair returns `"reused": true` and leaves the default unchanged.

Kora sorts object keys recursively before computing `ir_digest`. Reordering JSON fields reuses the same version. Array order, values and the supplied `meta.source_digest` still matter. Editing Python source can change that digest. Older versions remain available. Republishing a previously unsorted definition can create one new version after upgrade.

In `kora launchable-graphs classify_support --json`, confirm `graph_version_id`, `number`, and `params_schema` before starting work.

## Pin a version on trigger

Save the verified `graph_version_id` into `gv_v1` and pass it to `--graph-version`. Pinning ensures a concurrent deploy cannot swap the version under your run. An accepted trigger runs the agent and uses your model subscription.

```sh
gv_v1="gv_01J00000000000000000000001"
kora trigger classify_support \
  --graph-version "$gv_v1" \
  --param 'message="My parcel arrived three days late."' \
  --wait --json
```

Omit `--wait` to return the start receipt (`"outcome": "accepted"`, `"status": "pending"`) immediately and check `kora events` and `kora result` later.

## Roll back the default version

After deploying a second version (`gv_v2`), switch future unpinned starts back to `gv_v1`. Passing `--expected-graph-version` guards against overwriting a concurrent change.

```sh
gv_v1="gv_01J00000000000000000000001"
gv_v2="gv_01J00000000000000000000002"
kora set-default classify_support \
  --graph-version "$gv_v1" \
  --expected-graph-version "$gv_v2" \
  --json
kora launchable-graphs classify_support
```

Confirm that `kora launchable-graphs classify_support` now shows version `1` (`gv_v1`). If the default already changed, Kora refuses with `409 API002`.

Switching the default affects future unpinned starts (`kora trigger` without `--graph-version`, console launches on default, and local webhooks). Everything already pinned stays fixed.

- Pending and running runs finish on the `gv_` version recorded at acceptance.
- A [retry with the original key and arguments](./runs.md#retry-a-start-from-a-script) returns the receipt for the original version.
- Explicit `--graph-version "$gv_v2"` triggers still run `gv_v2` while it remains active.
- Existing [weekly schedules](./automation.md) keep the version configured in `kora schedule set`.

## Publish from a reviewed Git commit

To release a reviewed commit without picking up local working-tree edits, use [`examples/graph-from-git.sh`](https://github.com/realkarych/kora/blob/master/examples/graph-from-git.sh) from your `kora` checkout root. Set `REVIEWED_COMMIT` to the full 40-character lowercase SHA. The script reads the committed blob directly, checks the 64 KiB limit, compiles locally, and writes the deployment receipt beside the commit SHA.

```sh
cd "$HOME/src/kora"
REVIEWED_COMMIT="your-40-char-lowercase-sha"
(
  set -eu
  release="$(mktemp -d)"
  printf 'Private release files in %s\n' "$release"
  examples/graph-from-git.sh "$REVIEWED_COMMIT" \
    examples/support-topic/graph.py >"$release/graph.py"
  kora compile "$release/graph.py" --format json >"$release/graph.json"
  kora deploy "$release/graph.json" --json >"$release/$REVIEWED_COMMIT.json"
  cat "$release/$REVIEWED_COMMIT.json"
)
```

Kora saves the file SHA-256 in `meta.source_digest` without storing the Git commit SHA, so keep `$release` privately if you need a commit-to-version record.

## Team roles and protected graphs

On a team server (see [Team use](./team.md)), **Editor** runs `kora deploy` and `kora set-default`, **Viewer** runs `kora launchable-graphs`, and **Operator** runs `kora trigger` once an **Admin** enables the graph account.

If the installation owner protected a graph with `KORA_TEAM_GRAPH_PROTECTION`, direct `deploy` of a prompt change and direct `set-default` return `403`. Editors check the current revision and stage an immutable prompt candidate without changing the active default.

```sh
kora candidates support_topic --namespace default --json
kora stage-candidate candidate.json --expected-revision 1 --json
```

Verify `mode` and `revision` in `kora candidates` before staging, then check the returned `rc_` candidate ID.
