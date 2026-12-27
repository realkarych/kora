# Decide what to inspect after a CI failure

One Codex step reads a job name (1–128 characters) and a log excerpt (1–4096 characters). It returns `next_action` and a `quote` (1–160 characters). The [graph](graph.py) does not fetch CI data, reproduce a race, edit code or open a PR.

Kora maintains this example. Start from the root of a trusted checkout matching your [installation](../../docs/src/content/docs/install.md). Keep the [practice cases](cases.json) and graph at the same revision. Choose [personal execution](#try-one-log-at-a-time) or [team handoff](#hand-a-reviewed-version-to-a-teammate).

## Inspect offline

```sh
kora --version
git rev-parse HEAD
git status --short -- examples/ci-decision
kora compile examples/ci-decision/graph.py --format json
```

Check the commit and review any local changes. Compilation on macOS or Linux checks the graph without a model or service. The [offline rehearsal](../README.md#start-without-a-model) uses a cart assertion for the first case. Below we try a checkout failure and reuse the two controls.

## Try one log at a time

On an Apple silicon Mac, install and sign in to Codex `0.179.0` following the installation guide. Use a personal shell with team connection variables unset.

```sh
kora setup
kora doctor --personal
```

The health check cannot verify your login. These examples use `Harness.CODEX`. For Pi or Claude Code, select that service and change the harness in your own reviewed copy before compiling again.

**Each new run sends data to the model and consumes subscription quota.** Personal agents can use your shell and network. Only use trusted synthetic inputs. Publishing a new version of `default/ci_decision` makes it the default even if the subsequent start fails. Use a separate installation for experiments.

### 1. Which assertion failed?

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key flaky-checkout-001 \
  --param 'job="e2e-checkout"' \
  --param 'log="FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"' \
  --json
```

Expect `inspect_test` and a quote such as `AssertionError: expected ready, got pending`. This justifies inspecting the test. To investigate a race, reproduce the failure first. A fixed `time.sleep(2)` can hide it until an update takes three seconds. Check whether waiting for the order update with a timeout and keeping the original assertion solves it.

### 2. Did the test even start?

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key ci-runner-001 \
  --param 'job="integration-tests"' \
  --param 'log="Setup failed. Runner lost connection before tests started."' \
  --json
```

Expect `inspect_runner`. The words `Runner lost connection before tests started` explain why. Reject a claim that the connection failed *during* the tests.

### 3. Which earlier job has the evidence?

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key ci-upstream-001 \
  --param 'job="package"' \
  --param 'log="No artifact to package. Upstream build failed."' \
  --json
```

Expect `get_upstream_log` with `Upstream build failed`. Request the build log. Conflicting or insufficient evidence also calls for more information.

## Check the saved answer

Keep `run_id` and `graph_version_id` from each response. Replace `run_ID` with the returned run ID.

```sh
kora result run_ID --json
```

Check `node_path` is `triage`. Compare `output.next_action` with the expected action and find `output.quote` verbatim in that run’s log. Reject an empty, invented or irrelevant quote even if the run succeeded. [Compare saved runs](../../docs/src/content/docs/compare.md) checks the entire expected JSON, so a different valid quote can score as a mismatch.

For a lost response, repeat the same command with unchanged source, parameters and key. An accepted run returns the same ID without another agent turn. New work needs a new key. If deployment succeeded but the start failed, inspect the default before retrying.

## Review a recorded answer

Use the package run from step 3 as an Operator with transcript access. Replace `run_ID` with that run's ID. This check reads the retained input and result and records the finding. It makes no model call.

```sh
kora eval review run_ID --namespace default --json
printf '%s\n' '{"key":"package-check-1","operation":{"action":"assess","task_id":"package-001","expected":"get_upstream_log"}}' |
  kora eval review run_ID --namespace default --action --json
kora eval review run_ID --namespace default --json
```

Look for `entry.assessment.check`. A quote of “No artifact to package” occurs literally but only describes the consequence. Inspect its relevance even on a pass. Reuse the same key after a lost response. Open **Task waits and process review** on this run to prepare a draft for Git and [compare reviewed examples](../../design/run-review.md#compare-and-follow-up). A confirmed cause and a passing comparison can support a separate graph change. They provide no publication approval.

## Check a change to the graph

From the checkout root with the [development environment](../../design/verification.md#local-checks) installed, try the three recorded cases without a model or server.

```sh
uv run --offline --no-sync python -I -B examples/ci-decision/compare.py
```

Both versions score **1/3**. In B, the cart assertion goes to the right person but the evidence for the disconnected runner is invented. Check each case before keeping a rule. A missing answer blocks the decision too.

[Try different answers](../../design/evals.md#rehearse-a-ci-diagnosis-change-offline) with `--proposal unit-tests`. Then [preview a prompt change](../../design/evals.md#propose-one-ci-prompt-change-for-review) from the [improvement graph](improve.py). That graph asks a human whether the suggestion is worth testing. It cannot approve its own rollout. A preview gives you a patch for a separate Git review. Test it on fresh runs before claiming an improvement.

## Hand a reviewed version to a teammate

**Check availability first.** The [Compose stack](../../docs/src/content/docs/team-setup.md) starts a worker. Configure Codex separately for this example. The [handoff test](../../tests/team_authorization/installed_codex.py) uses local model replies. For live work, confirm the server admits a single local Codex step and the operator has verified the worker and model connection. A successful compile or deployment cannot confirm worker readiness.

**Prepare the release.** Your team owns its copy. Record the upstream commit, path and Kora version. Review changes to the graph, cases and permissions in Git. Test all three actions and quotes before rollout. Use a separate authenticated [team CLI session](../../docs/src/content/docs/team.md) per person. Share no credentials.

### Check the target as Editor

In the Team shell, run the [preflight check](../../docs/src/content/docs/releases.md#check-before-publishing) on the exact source you reviewed. No version is published and no worker is called.

```sh
kora preflight examples/ci-decision/graph.py --json
```

Read `installation.valid` and any findings, even on exit zero. A new graph can show `account: requires_publication` until an Editor publishes it and an Admin enables the graph account. A separate Operator can start it if the Editor lacks start permission. `executor: registration_only` confirms a matching registration. Verify the actual model connection separately. Compare the returned `ir_digest` with the release receipt, then rerun the check on the same source after account setup.

### Publish as Editor

For protected graphs follow the [release procedure](../../docs/src/content/docs/releases.md). Otherwise pause automatic starts and have a Viewer record the previous default ID if present. Set `REVIEWED_COMMIT` to the full reviewed commit ID in this checkout. The helper reads the committed file. Keep the private directory linking the commit, compiled source digest and deployment receipt. Kora does not verify Git review.

```sh
(
  set -eu
  release="$(mktemp -d)"
  printf 'Private release files in %s\n' "$release"
  examples/graph-from-git.sh "${REVIEWED_COMMIT:?Set the reviewed commit ID}" \
    examples/ci-decision/graph.py >"$release/graph.py"
  kora compile "$release/graph.py" --format json >"$release/graph.json"
  kora deploy "$release/graph.json" --json >"$release/$REVIEWED_COMMIT.json"
  cat "$release/$REVIEWED_COMMIT.json"
)
```

### Verify as a colleague

An Admin enables the graph account. Share the namespace, graph name, version number and `graph_version_id` from the team release. Personal version IDs do not transfer. The colleague uses their own Viewer, Operator and Transcripts grants.

```sh
kora launchable-graphs ci_decision --namespace default --json
```

Stop if the number, ID or `job` and `log` schema differ. In **Graphs**, verify the displayed version and enter the second case. Alternatively, set `RELEASE_ID` to the verified team ID and pin it explicitly. A live start consumes team model quota.

```sh
kora trigger ci_decision --namespace default \
  --graph-version "${RELEASE_ID:?Set the verified team version ID}" \
  --idempotency-key ci-handoff-001 \
  --param 'job="integration-tests"' \
  --param 'log="Setup failed. Runner lost connection before tests started."' \
  --wait --json
```

Reopen the result by run ID and confirm the same version ID, `inspect_runner` and a supporting quote. A retry with the same key must return the original run. Keep inputs paused if verification fails.

## Restore the previous default

For an unprotected graph, an Editor can restore an active compatible version. Set `PREVIOUS_ID` to the saved default ID and `CURRENT_ID` to the version you are replacing. If no previous version exists, keep automatic inputs paused.

```sh
kora set-default ci_decision --namespace default \
  --graph-version "${PREVIOUS_ID:?Set the previous active version ID}" \
  --expected-graph-version "${CURRENT_ID:?Set the current default ID}" --json
```

Have a Viewer confirm that the previous ID and schema are active again.

```sh
kora launchable-graphs ci_decision --namespace default --json
```

After a conflict or lost reply, read the catalog again before acting. Redeploying an existing version leaves the default unchanged. Accepted runs and replays keep their versions. Check explicit pins and schedules separately before resuming inputs.
