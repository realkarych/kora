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

The last column describes work for `master` after v0.1.3. These plans add to the released tools and offline exercises above. Check the installed release before depending on them.

| Question | Try now | Planned after v0.1.3 |
| --- | --- | --- |
| What do we check? | Write the expected action and evidence before reading the answer. | Define universal Review rules versioned with each graph. |
| Whose judgment do we trust? | Have two people label the same answers independently. Investigate disagreements. | Configure a read-only `AgentConfig` judge and calibrate it against blind human ratings. |
| Which tasks and models do we compare? | Fix the input set and report missing prices alongside [cost](./runs.md#cost). | Run a multi-model benchmark matrix and inspect the Quality vs Cost scatter plot. |
| Who proposes and releases a change? | Record a review comment. Have another engineer verify the change and a designated Editor release it. | Connect `remark`, `propose` and `graph_draft` to review and follow up after rollback. |
| What changed for Kora’s own team? | The [synthetic pilot](./ci-improve.md) had one recurrence and two incomplete prices. It cannot establish team savings. | Document actual work in `examples/dogfooding/`, including review time and failures that return. |
