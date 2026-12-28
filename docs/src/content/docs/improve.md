---
title: "How a team improves a workflow"
description: "Find a regression behind identical scores, stop the release, verify an approved version and restore the previous default."
sidebar: { label: "Improve a workflow" }
---

## Can we release with the same score?

**Stop the release.** In the [offline CI exercise](./ci-check.md#repeat-the-check-offline) A and B both score **1/3**. The recordings check the expected action and a literal quote in the same log. Read the rows before choosing a winner.

| Job and expected action | A | B | Decision |
| --- | --- | --- | --- |
| Cart assertion · `inspect_test` | Blames the runner | Checks the test and quotes `expected 12, got 10` | Fixed |
| Connection lost before tests · `inspect_runner` | Quotes `Runner lost connection` | Still chooses the runner but invents `during tests` | Regression |
| Missing package · `get_upstream_log` | Blames the test | Blames the runner | Both miss `Upstream build failed` |

A quote can be real and irrelevant. A reviewer still needs to explain why it supports the action. Keep the runner failure as a control, change one instruction and repeat all three cases. Require the fix to hold and every control to pass before independent review.

## Verify and roll back with CLI v0.1.3

1. In the [same profile](./settings.md), run `kora runs --graph ci_decision --json` and match the saved version IDs and inputs. [`kora eval compare`](./compare.md) reads paired runs without calling a model. It checks **the entire expected JSON**. Even a valid shorter quote can differ. Inspect every row, including incomplete pairs. Exit 0 alone allows regressions.
2. Pause automatic starts before publishing. Save the previous default with `kora launchable-graphs ci_decision --namespace default --json`. Check compatibility, [publish only a reviewed commit](./releases.md) and have a colleague [verify the Team ID and control](./examples.md#hand-off-the-decision-graph) before resuming.
3. If a deployed version regresses, keep starts paused. For an unprotected graph an Editor can [restore an active version](./releases.md#roll-back-the-default-version). Set `PREVIOUS_ID` to the saved good ID and `CURRENT_ID` to the default being replaced.

```sh
kora set-default ci_decision --namespace default \
  --graph-version "${PREVIOUS_ID:?Set the previous active version ID}" \
  --expected-graph-version "${CURRENT_ID:?Set the current default ID}" --json
kora launchable-graphs ci_decision --namespace default --json
```

Confirm the old ID and schema, then check the control again. On a conflict, missing previous version or mismatch, stop and consult the owner. Accepted runs keep their version. Check schedules and explicit pins separately.

## Five questions for the next review

The last column summarizes the five capabilities added on `master` after v0.1.3. They are not in the v0.1.3 CLI release yet; live models and judges stay opt-in, and the dogfooding examples run offline without claiming live team savings.

| Question | Try now in v0.1.3 | Added on `master` |
| --- | --- | --- |
| What do we check? | Write the expected action and evidence before reading the answer. | Version universal `@Graph(review=Review(...))` rules (`field_equals.v1`) and automatic single `node.evaluate` checks with each graph. |
| Whose judgment do we trust? | Have two people label the same answers independently. Investigate disagreements. | Configure a read-only `AgentConfig` judge and run `judge_preflight`, `judge` and blind `judge_calibrate` actions. |
| Which tasks and models do we compare? | Fix the input set and report missing prices alongside [cost](./runs.md#cost). | Run `matrix_preview` and `matrix_run` across models, harnesses and plain code, then inspect the **Quality vs Cost** scatter plot in the Console. |
| Who proposes and releases a change? | Record a review comment. Have another engineer verify the change and a designated Editor release it. | Record `remark`, `propose` bounded IR edits, build local `graph_draft` changes with replay, and track post-release recurrence and rollback advice. |
| What changed for Kora’s own team? | The [synthetic pilot](./ci-improve.md) had one recurrence and two incomplete prices. It cannot establish team savings. | Run the offline Personal pilot graphs and paired ledger in `examples/dogfooding/` to record review time and recurring failures before any savings claim. |
