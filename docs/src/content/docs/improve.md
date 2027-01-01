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

## Check a warehouse decision without a model

Use a Personal service and CLI built from the same `master` revision after v0.1.3. The example uses a built-in transform and makes no model calls. Choose a separate [test profile](./settings.md). Running the example publishes a version and selects it as the default for `warehouse_intake`.

An inspector flagged receipt 42 for inspection. The warehouse system sent it straight to stock. Save this graph as `graph.py` in an empty directory. The graph copies the actual destination. You supply the independent expectation when reviewing the run.

```python
from typing import Literal

from pydantic import BaseModel

from kora import Graph
from kora.graph import PARAMS, Copy, Input, Project, Review, Runtime, node


class Receipt(BaseModel):
    bin_code: Literal["stock", "inspect", "return"]


class Routing(BaseModel):
    destination: str


@Graph(
    namespace="default",
    runtime=Runtime.LOCAL,
    params=Receipt,
    review=Review(
        task="goods_in",
        step="read_bin",
        field="destination",
        outcomes=["stock", "inspect", "return"],
        refusals=[],
        baseline="inspect",
    ),
)
def warehouse_intake():
    _destination = node.transform(
        "read_bin",
        inputs=[Input("receipt", PARAMS)],
        op=Project([Copy("destination", "receipt.bin_code")]),
        output_schema=Routing,
    )
```

Record the warehouse decision.

```sh
kora run graph.py --param 'bin_code="stock"' --json
```

Copy `run_id` from the result into both commands below in place of `run_ID`. Check that `can_review` is true and the three `outcomes` match the graph. If they are absent, check your version, access and retained inputs before continuing.

```sh
kora eval review run_ID --namespace default --json
```

Submit the inspection requirement. The key identifies this assessment. Reuse it only for the same request.

```sh
printf '%s\n' '{"key":"intake-42-v1","operation":{"action":"assess","task_id":"receipt-42","expected":"inspect"}}' |
  kora eval review run_ID --namespace default --action --json
```

Expect `entry.assessment.check` to be `fail` with reason `wrong_action`. The run succeeded because it copied `stock` correctly. The inspector required `inspect`. Changing the expectation to agree with the output would hide the error.

To test a correction, use a fresh receipt under the corrected version and retain a case that already worked. The [review workflow](https://github.com/realkarych/kora/blob/master/design/run-review.md) also supports recorded comparisons and isolated single-agent trials. Live trials send the reviewed inputs to a configured provider and require explicit spending approval. An optional judge can inspect a passing check and its success event. You choose separately whether to share any step data. For a confirmed wrong action by a single agent, `prompt_revision` can propose one added instruction. An independent reviewer checks the replay before a local draft. Release remains a separate decision.

In Console, **Compare recorded variants** and **Recorded only** in the benchmark builder accept up to 64 attempts and 400 events per saved run. The attempt count includes retries across all steps. To set a lower limit in the API, CLI or MCP, pass the same `limits.max_attempts` in `matrix_preview` and `matrix_run`. Live trials still make one inference call per graph trial.

For a built-in checker, Console cannot match a new preview to a finished benchmark saved under the former four-attempt limit. To prepare that comparison for review, send a new command with `action` set to `handoff` through `kora eval review RUN --namespace NS --action --json` or `kora_run_review`. Include the original `benchmark_key`, `cause_id`, `cases` and any `soft_usd` budget.

Before proposing a change, check that the target run has at most 14 retained review entries, including confirmation. The proposal and benchmark need the two remaining places in the 16-entry history. Other recordings can use all 16. If the proposal fails this check, Kora makes no reservation. Choose another eligible recording and preview the plan again.

After pinning the new version, use fresh runs for follow-up. Kora excludes comparison recordings identified in either version’s review sample.

## Set up an AI judge

This feature is on `master` after v0.1.3. A judge can answer a question that the exact check misses. For example, the right team received a parcel, but did the answer explain why customs clearance was needed?

1. Open a finished production run in Console. Under **More → Task waits and process review**, open **Evaluate this run or prepare a case**. You need Operator and Transcripts access and a version with a review rule.
2. Check the step and destination. Turn on **AI judge** and select **Step output**, **Step inputs** or both. Output is selected initially when available. Inputs start off. A disabled switch means the service has no [configured destination](./settings.md#choose-a-judge) for step data.
3. Read the question from the graph or enter one short question. An author can set it once using `criterion="Does the answer explain why customs clearance was needed?"` in `Review(...)`. Keep private information out of the question. Choose **Save AI judge**.

Saving makes no model call. The setting applies to your assessments of this version across runs. **Assess** can send the selected data and use quota after the exact check passes. Running the graph alone never asks the judge. The warehouse example above fails the exact check, so it still makes no judge call.

**Check the contents first.** Each option shares the complete selected value. An input bound to all parameters includes every parameter. Kora adds the question and evidence references. It does not add system prompts, logs or other steps' results separately. If a source exceeds 2,048 UTF-8 bytes including its JSON wrapper, Kora records `insufficient_evidence` without sending a partial request.

When you assess the same run again in Console, the form reuses the task reference already recorded by an earlier assessment or remark on that run (case drafts stay separate, and unassessed runs start empty). If a review action hits a time, size or network error, choose **Refresh review** to check whether Kora already saved an assessment before retrying with the same request key.

The judgment is advice. Read `entry.assessment` and decide whether a person needs to act. In CLI or MCP, omit `judge` on `assess` to use the saved choice, or set `judge=false` to skip it once. To stop future calls, switch off **AI judge** and save. Refresh after a conflicting change. [The API guide](https://github.com/realkarych/kora/blob/master/design/run-review.md#save-an-ai-judge-for-a-step) gives the same controls for scripts.

## Five questions for the next review

The last column summarizes the five capabilities added on `master` after v0.1.3. They are not in the v0.1.3 CLI release yet; live models and judges stay opt-in, and the dogfooding examples run offline without claiming live team savings.

| Question | Try now in v0.1.3 | Added on `master` |
| --- | --- | --- |
| What do we check? | Write the expected action and evidence before reading the answer. | Version universal `@Graph(review=Review(...))` rules (`field_equals.v1`) and automatic single `node.evaluate` checks with each graph. |
| Whose judgment do we trust? | Have two people label the same answers independently. Investigate disagreements. | Configure a read-only `AgentConfig` judge and run `judge_preflight`, `judge` and blind `judge_calibrate` actions. |
| Which tasks and models do we compare? | Fix the input set and report missing prices alongside [cost](./runs.md#cost). | Run `matrix_preview` and `matrix_run` across models, harnesses and plain code, then inspect the **Quality vs Cost** scatter plot in the Console. |
| Who proposes and releases a change? | Record a review comment. Have another engineer verify the change and a designated Editor release it. | Record `remark`, `propose` bounded IR edits, build local `graph_draft` changes with replay, and track post-release recurrence and rollback advice. |
| What changed for Kora’s own team? | The [synthetic pilot](./ci-improve.md) had one recurrence and two incomplete prices. It cannot establish team savings. | Run the offline Personal pilot graphs and paired ledger in `examples/dogfooding/` to record review time and recurring failures before any savings claim. |
