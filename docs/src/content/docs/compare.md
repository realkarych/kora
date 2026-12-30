---
title: "Compare saved runs across versions"
description: "Check whether a new graph version fixed failures or regressed on saved runs, enforce jq gates, and understand comparison limits."
sidebar: { label: "Compare versions" }
---

[Can we release with the same score?](./improve.md) Review three recorded CI diagnoses and a rollback before comparing your own saved runs.

After changing the prompt in `classify_support` and running the new version on your test messages, compare its saved results against the previous version with `kora eval compare`. The command reads existing runs only, makes no model calls, and never changes the default version.

## Collect two versions and paired run IDs

You need two distinct deployed `gv_` versions of one graph and one saved run per version for each case with the **exact same canonical input parameters**. Reading comparisons requires namespace read access and `transcripts` (`403 API005` without `transcripts`).

From any terminal connected to your running service, list your saved runs to get both `graph_version_id` values and the matching `run_id` pairs.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora runs --graph classify_support --json
```

## Write the comparison file

Save `comparison.json` in `$HOME/kora-tutorial` with 1 to 8 cases, replacing the sample `gv_` and `run_` IDs with yours. Keep the request within 64 KiB and each `expected` object within 16 KiB and 16 nesting levels. Use each case ID and each run ID once.

```json
{
  "baseline_version_id": "gv_01J00000000000000000000001",
  "candidate_version_id": "gv_01J00000000000000000000002",
  "cases": [
    {
      "id": "late-parcel",
      "baseline_run_id": "run_01J00000000000000000000001",
      "candidate_run_id": "run_01J00000000000000000000003",
      "expected": {"topic": "delivery"}
    },
    {
      "id": "double-charge",
      "baseline_run_id": "run_01J00000000000000000000002",
      "candidate_run_id": "run_01J00000000000000000000004",
      "expected": {"topic": "billing"}
    }
  ]
}
```

Decide each `expected` object before looking at candidate outputs. Kora compares full JSON equality (object key order is ignored, while array order, keys, values, and scalar types such as `true` versus `1` must match) and rejects any pair with differing saved inputs or pinned versions (`422`).

## Run the comparison and enforce a jq gate

Run `kora eval compare` from `$HOME/kora-tutorial` with `comparison.json` on stdin.

```sh
cd "$HOME/kora-tutorial"
kora eval compare classify_support --namespace default < comparison.json
```

Check the counts (`Passed`, `Fixed`, `regressed`, `still passing`, `still failing`, `incomplete`) and each case row. Each side reports `pass`, `fail`, `pending`, `running`, `failed`, `cancelled`, `missing` (missing or expired result), or `unavailable` (unreadable evidence). Either side without a verified result marks that pair `incomplete`.

`kora eval compare` exits `0` whenever the comparison completes, even if cases regressed or failed. Use `jq -e` to fail a script or CI job on regressions or incomplete pairs.

```sh
kora eval compare classify_support --namespace default --json \
  < comparison.json > report.json &&
  jq -e '.counts.regressed == 0 and .counts.incomplete == 0' report.json
```

That check still exits `0` when both versions fail the same case (`still_failing`). To require every submitted case to pass on the candidate as well, run this check on `report.json`.

```sh
jq -e '
  .counts
  | .total > 0 and .incomplete == 0 and .candidate_passed == .total
' report.json
```

The JSON report omits `expected` objects, actual outputs, and run inputs.

If you see `API002 read_budget_exceeded`, the service returned no report. It has five seconds to read all pairs, even for a small request. If the service was busy, run only `kora eval compare` again later with the same file. This reads the saved runs without calling the model. If the set is large, split it into smaller groups and check every group. A single saved result still has a 1 MiB limit.

## What saved comparison leaves unchecked

`kora eval compare` checks only the saved runs you submit. It does not rerun the model, save a suite or report, detect omitted cases, or verify your expectations. Because baseline and candidate runs executed at different times, it cannot prove identical upstream model behavior or external data. Inspect every `still_failing` and `incomplete` pair before switching defaults in [Releases and rollback](./releases.md).

## Assess a saved run

Set `run_id` to a completed `ci_decision` run from the checkout lesson. In v0.1.3, `can_review` requires Operator and Transcripts access, a production run with retained evidence and a supported graph (`ci_decision` or the recorded `flaky_test` example); on `master`, custom graphs use versioned review rules summarized in [Improve a workflow](./improve.md). For the same action, retry with the same key and payload. Keep the JSON within 64 KiB.

```sh
kora eval review "$run_id" --json > review.json &&
  jq -e '.can_review == true' review.json &&
  kora eval review "$run_id" --action --json <<'JSON'
{"key":"checkout-1","operation":{"action":"assess","task_id":"ci_decision","expected":"inspect_test","judge":false}}
JSON
```

Even after exit 0, read `check`, `judge` and `needs_human_review` in `entry.assessment`. With `judge=false`, the example above checks the expected action and looks for the exact quote in the log. It records `judge=not_selected`.

In v0.1.3, `judge_enabled=true` means you can request a verdict. It requires Operator and Transcripts access, `ci_decision` and a judge configured on the service (see [Improve a workflow](./improve.md) for configurable judges on `master`). Kora can save an assessment even if the judge is unavailable.

**Why can a passing check still need human review?** Kora sends only approved log excerpts to the judge. The full quote in the [checkout lesson](./ci-run.md) passes the check but falls outside that set. When `judge=true` and the filter blocks this quote, Kora records `check=pass`, `judge=insufficient_evidence` and `needs_human_review=true` without calling the judge. In this case `model` and `request_digest` stay `null`. Review the original answer against the log without rerunning the graph.

Personal leaves the local judge off by default. Run `kora down`, then `KORA_PERSONAL_JUDGE=1 kora setup --claude` to use Claude Code, or choose Codex or Pi as the primary client. For this CI quote check, only an assessment with `judge=true` requests a verdict. Use a fresh key for a new assessment. The client receives filtered evidence, uses your subscription quota and can use its local permissions. Treat the verdict as advice.

`sample` includes the selected run and at most seven recent production peers of the same graph version. Nonproduction runs are reviewed individually. Check `partial` before interpreting `steps`, which aggregates this sample. Use `kora cost "$run_id"` for one run.

On `master` after v0.1.3, graphs with their own review rule also have [saved AI judge settings](./improve.md#set-up-an-ai-judge). Those settings belong to the operator and version. They leave the filter for the CI lesson unchanged.

Use the same version of the CLI, SDK and service for run reviews. A v0.1.3 client can reject newer reports that include `configurable_judge` or `matrix_profiles`, even when both features are off.

## Team paired evaluations and experiments

`kora eval compare` reads existing runs in personal and team modes. In a team test environment with recorded responses and a protected `support_topic` graph, `kora eval reports` and `kora eval action` create new paired runs against a pinned suite before a manual release decision, and `kora experiment show` and `kora experiment action` run a synthetic blind-labeling queue. See [`examples/support-topic/evals/README.md`](https://github.com/realkarych/kora/blob/master/examples/support-topic/evals/README.md).

### Compare your own labels in Team

On `master` after v0.1.3, a protected Team graph can define its own choices for paired evaluations and blind labeling. For example, accepting an ineligible return can cost money. Mark that direction as critical. Rejecting an eligible return is a different mistake.

```python
from typing import Literal

from pydantic import BaseModel, Field

from kora.graph import PARAMS, Harness, Input, Review, Runtime, graph, node


class Params(BaseModel):
    message: str = Field(min_length=1)


class Decision(BaseModel):
    topic: Literal["accept", "deny", "escalate"]


@graph(
    namespace="default",
    runtime=Runtime.LOCAL,
    params=Params,
    review=Review(
        task="returns",
        step="classify",
        field="topic",
        outcomes=["accept", "deny", "escalate"],
        refusals=["escalate"],
        baseline="escalate",
        critical=[{"expected": "deny", "observed": "accept"}],
    ),
)
def returns():
    _classify = node.agent(
        "classify",
        harness=Harness.CODEX,
        inputs=[Input("data", PARAMS)],
        prompt="Decide whether to accept or deny a return. Escalate if unsure.",
        output_schema=Decision,
    )
```

Save the example as `graph.py` and check it offline.

```sh
kora compile graph.py --format json
```

Check that `graph.review.critical` lists `deny` as the expected answer and `accept` as the observed answer.

For the comparison, use the recorded Team test environment with pinned responses for both versions. You need a local Codex step named `classify`, one required `message` and a result with just `topic`. Only the prompt may differ between A and B. Keep the rule and the order of outcomes identical to the output schema.

Use `{"check":"review.exact.v1","repeats":1,"seconds":300,"require_price":false}` as the evaluation rules and, for example, `{"topic":"deny"}` as the expected answer. Kora reads the choices and critical pairs from the graph. Check them in the plan before authorizing the series.

- Omit `critical` to compare versions without a blind queue. With 1–32 distinct directed pairs, reviewers choose from the graph's labels without seeing the model answers. If the choices include both `billing` and `other`, keep the critical pair from `billing` to `other`.
- A critical mismatch stops intake and blocks release. Correcting a label updates the score. The recorded critical mismatch still blocks release.
- Existing support and quote checks keep their original choices. See [paired evaluations](https://github.com/realkarych/kora/blob/master/design/evals.md#paired-staging-evaluations) and [blind review](https://github.com/realkarych/kora/blob/master/design/experiments.md).
