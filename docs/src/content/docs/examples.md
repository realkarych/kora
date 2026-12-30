---
title: "Examples"
description: "Diagnose a failed CI job, check a quote and share a pinned graph with a teammate. Start offline without a model."
sidebar: { label: "Examples" }
---

**Why did checkout fail?** [Try the four CI lessons](./ci-tutorial.md) with a single file or a recorded answer. [Kora’s Git examples](https://github.com/realkarych/kora/blob/master/examples/README.md) cover three ways to investigate it. These graphs do not reproduce the failure, edit tests or open pull requests.

| Goal | Example | Environment |
| --- | --- | --- |
| Choose the next step and cite evidence | [`ci_decision`](https://github.com/realkarych/kora/blob/master/examples/ci-decision/README.md) | One Codex step on macOS or Linux or a team server with a compatible worker |
| Check a diagnosis against the original log | [`ci_triage`](https://github.com/realkarych/kora/blob/master/examples/ci-triage/graph.py) | Two Codex steps on macOS or Linux or a Team server with a local worker |
| Spot invented evidence | [`checked-review`](https://github.com/realkarych/kora/blob/master/examples/checked-review/rehearse.py) | Offline rehearsal with recorded answers |

## Start without a model

The [diagnosis exercise](./ci-check.md) and [timing comparison](./ci-improve.md) work in your browser. For the terminal examples, [install Kora](./install.md) and use a trusted checkout matching your installation. The commands below leave an existing directory untouched.

Use `kora --version` and choose the matching source revision from the release page. For CLI 0.1.3, [download the complete source archive for lessons 3 and 4](https://github.com/realkarych/kora/archive/refs/tags/v0.1.3.zip). Extract it outside your working checkout. The archive includes the recorded cases, both graphs and the virtual clock checker. For a different version, use its corresponding release instead of the latest branch.

```sh
mkdir -p "$HOME/src"
test -e "$HOME/src/kora" ||
  git clone --branch v0.1.3 https://github.com/realkarych/kora.git "$HOME/src/kora"
```

On macOS or Linux, confirm the Kora version and commit and review any local changes. Compilation checks the graph without deployment or a model call. Check worker readiness separately.

```sh
cd "$HOME/src/kora"
kora --version
git rev-parse HEAD
git status --short -- examples
kora compile examples/ci-decision/graph.py --format json
```

Try the [quote exercise](https://github.com/realkarych/kora/blob/master/examples/checked-review/README.md) without an account or service. Use the Python interpreter from a source installation below.

See [Python integrations](./integrations.md) to verify imports. For the model-free `Project` example, save [the complete graph](./nodes.md) as `echo.py`.

```sh
"$HOME/.local/share/kora/app/bin/python" -I -B examples/checked-review/rehearse.py
```

Judge the support messages with `accept` or `reject`, then choose 1, 2 or 3 for each CI log. Answer B fixes the first decision but invents a quote in the runner case. Type `q` to stop. This saves no decisions. The team Inbox exercise requires a separate test installation.

### Check the fix and compare versions

In the [flaky-test exercise](https://github.com/realkarych/kora/blob/master/examples/flaky-test/README.md), the checker reproduces a race. A two-second sleep fails when the order takes three seconds. Waiting for the update passes all four schedules and times out when the update never arrives.

Compare [two sets of recorded answers](https://github.com/realkarych/kora/blob/master/examples/ci-decision/README.md). Both versions score 1/3. The second fixes one case and breaks another. Use the same interpreter as in the exercise above.

```sh
"$HOME/.local/share/kora/app/bin/python" -I -B examples/ci-decision/compare.py
```

For a [24-task pilot](https://github.com/realkarych/kora/blob/master/examples/outcomes/README.md), include the whole team’s time, rejected work and failures that return after merge.

## <span id="choose-the-next-step-on-a-personal-mac"></span>Diagnose CI on macOS or Linux

[Set up your client](./install.md#client) and sign in. On Apple silicon you can use the optional Codex `0.179.0` download. For Codex use a Personal shell without Team connection settings. The health check does not test your login.

```sh
kora setup
kora doctor --personal
```

For Pi or Claude Code, use the matching setup option and replace every `Harness.CODEX` in your own copy with `Harness.PI` or `Harness.CLAUDE` before recompiling.

Check `kora preflight examples/ci-decision/graph.py --json` in the copy you plan to use. Confirm `installation.valid=true` and [inspect worker and permission checks](./releases.md#check-before-publishing).

**Personal agents can run commands and access the network.** Use trusted graphs and synthetic logs. Each new run sends data to the model and uses subscription quota. A newly published version becomes the default even if the start then fails. Try these in a dedicated installation.

The [`ci_decision` graph](https://github.com/realkarych/kora/blob/master/examples/ci-decision/graph.py) takes a `job` name (1–128 characters) and a `log` excerpt (1–4096 characters). Check each of the three answers below.

Without `--idempotency-key`, each `kora run` command starts a new run. The CI examples below supply a key on the first attempt so you can [retry safely](./runs.md) if the reply is lost.

### Inspect the test

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key flaky-checkout-001 \
  --param 'job="e2e-checkout"' \
  --param 'log="FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"' \
  --json
```

Expect `output.next_action` to be `inspect_test` with a literal `output.quote` such as `AssertionError: expected ready, got pending`. One failure cannot establish a race. If you reproduce one, wait for the order update with a timeout and keep the original banner assertion. A fixed `time.sleep(2)` can fail on a three-second update.

### Inspect the runner

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key ci-runner-001 \
  --param 'job="integration-tests"' \
  --param 'log="Setup failed. Runner lost connection before tests started."' \
  --json
```

Expect `inspect_runner`. Verify that the quote supports a connection loss **before** the tests started.

### Get the upstream log

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key ci-upstream-001 \
  --param 'job="package"' \
  --param 'log="No artifact to package. Upstream build failed."' \
  --json
```

Expect `get_upstream_log` and evidence such as `Upstream build failed`. Conflicting or insufficient evidence also calls for more information.

Save each `run_id` and `graph_version_id`. Replace `run_ID` below to read the answer again. Reject a missing or irrelevant quote even if the run succeeded. [Compare saved runs](./compare.md) checks the full expected JSON, including the exact wording of the quote.

```sh
kora result run_ID --json
```

If a reply is lost, repeat the command with the same file, parameters and key. An accepted run returns the same ID without another model call. Choose a new key for new work.

### Two-agent CI triage

`ci_triage` runs `triage` to classify a failed CI log and quote one line, then passes the original inputs and `triage.summary` to `check_evidence` (two agent steps in total).

```sh
kora run examples/ci-triage/graph.py \
  --idempotency-key triage-checkout-001 \
  --param 'job="e2e-checkout"' \
  --param 'log="FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"' \
  --json
```

Check `node_path` (`"check_evidence"`) and `output` (`supported` and `next_step`). A run can succeed structurally with `"supported": false`, so read the values directly.

To find the draft that `check_evidence` read, replace `run_ID` with your run ID. From the artifact list, substitute the `StructuredOutput` ID for `check_evidence` in place of `art_ID`. This uses the default personal directory.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora artifacts run_ID
kora lineage art_ID --direction upstream
```

## Hand off the decision graph

Your team owns the copy it adopts. Record the source commit, path and Kora version. Review changes in Git and repeat all three cases. Verify the harness, namespace and graph name. Both `review` and `feedback` declare `default/feedback`, so use distinct names if you need both.

1. [Compose](./team-setup.md) starts a worker. Configure Codex separately for this graph. The handoff test uses local replies. Before live work, check graph compatibility, worker readiness and model access.
2. Pause automatic starts and record the current default ID if present. For an unprotected graph, an Editor [publishes from a reviewed commit](./releases.md) using `examples/ci-decision/graph.py`. Keep the receipt with the commit ID. An Admin enables the graph account.
3. A colleague with [Viewer, Operator and Transcripts](./team.md) opens a separate authenticated team session and checks the published schema, version number and ID against the handoff.

```sh
kora launchable-graphs ci_decision --namespace default --json
```

Stop on any mismatch. In **Graphs**, confirm the Team version again. With permission to use team quota, start it with `job` set to `integration-tests` and `log` set to `Setup failed. Runner lost connection before tests started.` This sends both fields to the configured agent. Reopen the result by run ID. Confirm the version, `inspect_runner` and a verbatim quote supporting the loss of connection before testing. Return the run ID and verdict. See [pinning a trigger](./releases.md#pin-a-version-on-trigger) to select the exact Team ID.

If a new default regresses, keep inputs paused. For an unprotected graph, an Editor can [restore the previous active version](./releases.md) with `kora set-default` and the expected current ID. Recheck the default before resuming. Accepted runs keep their versions. Update schedules and other explicit pins separately.

## Other examples

Use `kora demo --run` in a personal shell after setup to classify four messages. Expect `delivery` for M1 and M4 and `billing` for M2 and M3. This spends quota and can change the default `feedback` version. By default, repeating `kora demo --run` returns the same run. To start a fresh demo, supply a new key with `--idempotency-key`.

| Example | What it shows | Where it runs |
| --- | --- | --- |
| [`feedback`](https://github.com/realkarych/kora/blob/master/examples/feedback/README.md) | Single agent labeling `M1`..`M4` as `delivery` or `billing` | macOS or Linux (`kora setup` or `kora demo --run`) |
| [`weekly_report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/README.md) | Agent grouping plus Python check ranking topics by unique customers | macOS or Linux (`kora setup`) |
| [`match_request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py) | CEL branch routing one match to `link` and other counts to `review` | macOS or Linux (`kora setup`) |
| [`compare_matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/README.md) | Two agents compared by cause and symptom plus model-free list intersection | macOS or Linux (`kora setup`) |
| [`walking-skeleton`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py) | Static compile of an agent, command gate, and CLI approval | Offline compile (macOS, Linux) |
| [`sql_orders`](https://github.com/realkarych/kora/blob/master/examples/sql_orders/graph.py) | Two-candidate SQL benchmark and bound VCS approval plus offline SQLite check | Offline compile and Python script |
| [`review`](https://github.com/realkarych/kora/blob/master/examples/review/graph.py) | Single agent followed by a `node.human_input` Inbox review | Team profile with a compatible worker |
| [`support-topic` evals](https://github.com/realkarych/kora/blob/master/examples/support-topic/evals/README.md) | Protected team graph using recorded Codex responses and a synthetic A/B queue | Local team stand (recorded responses) |

### Weekly report with customer deduplication

`weekly_report` pairs an agent (`triage`) with the built-in `feedback_report` step (`rank`). Python rejects invented, missing, or duplicate message IDs and counts unique `customer_id` values per topic.

Kora 0.1.3 accepts only `billing` and `delivery` in `groups` mode. On `master`, set the topics in the agent’s output schema. For warehouse incidents, change the prompt, set `enum=["warehouse", "damage", "returns"]` on `topic` and use `max_items=3` on `groups`. Use up to 128 distinct topics with the same syntax as message IDs.

In this batch, customer `C1` sends two delivery complaints (`M1` and `M3`), `C3` sends `M4`, and `C2` sends one billing message (`M2`).

```sh
kora run examples/weekly-report/graph.py \
  --param 'messages=[
    {"id": "M1", "customer_id": "C1", "text": "My parcel is late."},
    {"id": "M2", "customer_id": "C2", "text": "I was billed twice."},
    {"id": "M3", "customer_id": "C1", "text": "Still waiting for my parcel."},
    {"id": "M4", "customer_id": "C3", "text": "My shipment never arrived."}
  ]' \
  --json
```

Check `node_path` (`"rank"`) and `output.topics`. Expect `delivery` first with `customers` equal to `2` across `M1`, `M3`, and `M4`, and `billing` second with `customers` equal to `1` on `M2`. Opening the run in [the web console](./console.md) displays this output as the **Feedback report** table. For scheduled runs, see [`examples/friday-report/README.md`](https://github.com/realkarych/kora/blob/master/examples/friday-report/README.md) and [Weekly schedules](./automation.md).

To build your own multi-step transforms and branches, continue to [Build a multi-step graph](./graphs.md) and [Python DSL](./dsl.md).
