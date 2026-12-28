# Review a saved run

Open **Task waits and process review** on the current run in Console. An engineer can see what is waiting, who can act and which observations support the diagnosis. A graph author can open another run from the version sample, evaluate a retained result, export a draft, compare recordings and review a suspected cause. Publication approvals stay in Inbox. See the [CI walkthrough](../examples/ci-decision/README.md#review-a-recorded-answer) and [view definitions](console-workflow-views.md).

## One run, two operations

| HTTP under `/api/v1/namespaces/{ns}/runs/{run}/review` | CLI with `--namespace NS --json` | Operating MCP tool |
| --- | --- | --- |
| GET returns `RunReview` | `kora eval review RUN` | `kora_run_review(namespace, run_id)` |
| POST accepts `ReviewCommand` and returns `ReviewReceipt` | `kora eval review RUN --action` reads JSON on stdin | `kora_run_review(namespace, run_id, command)` |

The server publishes the [wire types](../src/kora/models/run_review.py) in OpenAPI when saved results are available. The same-origin Console route uses the session and requires CSRF protection on POST. Requests take at most five seconds with up to 64 KiB of JSON and a 512 KiB response. Reads neither call a provider nor write data.

Read permission exposes [timings](run-analytics.md) and cost coverage for the selected run and up to seven recent production peers of the same version. Each journal covers at most 400 events. An open wait has no known end. The sum of work across branches can exceed elapsed time. Transcript access also exposes up to 16 recent retained entries for the selected run and groups derived from the sample. The API rechecks authority before delivery.

Every command requires Operator and transcript access. Use a stable, non-sensitive `key` and an `operation` object. A saved key binds the actor and full command to the selected run. Retry an uncertain request unchanged. Changing the payload under a saved key conflicts. A different key requests new work. Drafts and previews leave no saved entry.

Only finished production recordings with a known, live retention snapshot qualify. Drafting, assessment and comparison require complete saved inputs within 16 KiB per recording. The API checks the persisted trigger, version and evaluation or experiment links. It excludes reruns, trial versions and unrecognized origins. Every source must belong to the authorized namespace. Derived records expire with the earliest applicable transcript or artifact deadline across all sources. See [storage](data.md#ordering-and-migration).

## Declare a review rule

Use `Review` from `kora.graph` on a local graph with a structured result. Pick one top-level agent or command and a required string field of its output. The field can belong to an intermediate step. For example, an order router can review the shipping decision even if the final step returns a receipt.

```python
from typing import Literal

from pydantic import BaseModel

from kora import Graph
from kora.graph import PARAMS, Input, Review, Runtime, node
from kora.harness import Harness


class Parcel(BaseModel):
    country: str


class Route(BaseModel):
    lane: Literal["domestic", "customs", "hold"]


@Graph(
    namespace="default",
    runtime=Runtime.LOCAL,
    params=Parcel,
    review=Review(
        task="shipping",
        step="route",
        field="lane",
        outcomes=["domestic", "customs", "hold"],
        refusals=["hold"],
        baseline="hold",
    ),
)
def parcel_router():
    _route = node.agent(
        "route",
        harness=Harness.CODEX,
        inputs=[Input("data", PARAMS)],
        prompt="Choose domestic for US, customs for FR and hold otherwise.",
        output_schema=Route,
    )
```

Choose a stable task name and up to 32 distinct non-sensitive labels. Each reference starts with an ASCII letter or digit and uses at most 64 ASCII letters, digits, dots, underscores or hyphens. The step must also be a valid node ID. List every refusal, or use an empty list. Choose a constant baseline from the vocabulary before comparing runs. Here it always holds the parcel.

The compiler and deployment checks validate the target. The version stores `graph.review` with kind `field_equals.v1`. The API reads the verified version pinned by the run. A pass requires a successful recording, a retained verified output for that step and exact equality with the expected label. An unknown output fails. A missing or skipped output is incomplete. The rule grants no installation, module, model, secret or publication rights. Each installation still checks the graph and authorizes the caller independently.

With exactly one Personal `node.evaluate` and no explicit rule, review selects that step's `outcome` automatically. The task is `evaluator`, the baseline is `fail`, and `fail` and `incomplete` count as refusals. Use `pass`, `fail` or `incomplete` as the expected outcome. An evaluator error cannot pass this check. For example, a graph may correctly return `incomplete` on a sample of 99 measurements. Its assessment then passes against an independently reviewed expectation of `incomplete`. The worker ran the version's pinned module when producing the recording. Review never loads or executes the module. Declare an explicit rule when several evaluators exist or to distinguish related tasks.

## Evaluate and curate

Read `can_review` before submitting a command. For custom rules, eligible operators also receive the allowed `outcomes`. The original CI and checkout examples retain their existing wire format. For example, pipe the following JSON into `kora eval review RUN --action --namespace default --json` or supply it as the `command` for `kora_run_review`.

```json
{"key":"parcel-17-check","operation":{"action":"assess","task_id":"parcel-17","expected":"customs"}}
```

- `assess` takes a stable task reference, an expected behavior and optional `judge`. For `ci_decision`, check the action and a nonempty literal quote in the saved log. For the exact synthetic [checkout fixture](../examples/flaky-test/README.md), use `change` and check the saved edit on ordinary, missing and stale updates. A fixed sleep fails even if every ordinary run passes. No submitted code executes. A run's completion, its mandatory check and its advisory judgment remain separate.
- `draft` takes `case_id`, `task_id`, `revision` and `source`. It returns identifiers, digests and the custom review rule, when present, with `reproducible=false`. Inspect the fixture, verify the revision and remove sensitive content before adding a [reviewed example](../src/kora/protocols/eval_cases.py) to Git. Record the partition, reviewer, label revision, expected behavior and sanitization outcome. The curator attests to reproducibility. The API checks live recordings against the supplied pins. It cannot certify Git review or fetch an arbitrary repository.

To reuse a Git case, keep the draft pins and rule intact, add the reviewed fields and set `reproducible=true` only after verification. Supply the document as `operation.example` on `assess`, with matching `task_id` and `expected`. The selected run may be the source or a new production recording with identical inputs and rule. Both sources must still be accessible and retained. Use the same example for `preview` and `benchmark`. Renaming the graph does not change the rule. Changing any part of the rule requires a new comparison with matching pins.

## Optional CI quote judge

The server defaults to disabled. Personal can opt in at startup with `KORA_PERSONAL_JUDGE=1`. The [local adapter](../src/kora/standalone/personal_judge.py) runs the primary subscription client once in a scratch directory with the filtered CI evidence below. Kora supplies no registered checkout and requests no MCP access. The prompt asks the client to avoid tools. Claude Code runs in read-only mode with only structured output enabled. Codex and Pi retain their [personal tool permissions](trust.md#trusted-personal-coding). Kora requires a literal citation and reported token usage, records the returned model and allows ten seconds for a turn. The same single-call limit, explicit assessment request and replay rules apply. Personal refuses simultaneous local and HTTPS configuration.

To enable the narrow HTTPS adapter set all three server variables `KORA_REVIEW_JUDGE_URL`, `KORA_REVIEW_JUDGE_MODEL` and `KORA_REVIEW_JUDGE_TOKEN`. Use a trusted public HTTPS endpoint without user information, query or fragment. The token must contain 8 to 4,096 visible ASCII characters. The API registers it for diagnostic masking while serving. Each call resolves the configured host and refuses the entire answer if it includes a non-public address. The connection uses a checked IP while preserving the original authority for the Host header and TLS verification. Redirects and environment proxies are disabled. Each assessment still requires explicit selection. One call can run at a time per API instance. The server reserves the key before calling so an interrupted assessment stays unavailable on replay.

The [adapter](../src/kora/api/review_judge.py) sends a bearer-authenticated JSON request containing `model`, `request_digest`, `request` and `max_output_tokens=512`. The [request](../src/kora/engine/judge.py) contains the versioned question, run and event references, a checked action, an allowlisted literal quote and confirmed phrases from the synthetic log. Arbitrary log text, prompts, transcripts, tools, credentials from the run and case labels are excluded. An unavailable provider takes precedence over a failed check. Failed checks never call the judge.

The endpoint returns uncompressed `application/json` containing `JudgeReply` with the same digest, a typed verdict with rationale and citations, token counts and optional cost in microdollars. The API limits the response to 16 KiB, three seconds and 4,096 total reported tokens. It checks citations against the submitted facts and discards free text. The stored label, event reference, profile and usage support human review. This rubric is uncalibrated. It cannot turn a failure into a pass or approve a release.

## Compare and follow up

1. Submit `preview` with a `cases` array of reviewed `example` and `candidate_run_id` pairs. The first example anchors the route. Use distinct tasks in one partition and two pinned graph versions. Each pair needs matching inputs. Supply optional `human_minutes` in code, baseline and candidate order. Add up to two further rounds per case using `additional` with fresh recording IDs for both versions and optional effort. Every case needs the same number of rounds.
2. Check the plan digest, counts and recorded costs. An optional `soft_usd` is a canonical decimal string. Missing prices leave `usd_estimate` null and retain a known subtotal. A `benchmark` request must repeat the cases and threshold with the preview digest. Unknown or excessive cost requires explicit `accept_unknown_or_over=true`.
3. The [recorded comparison](eval-analysis.md) checks a plain rule and two saved outputs sequentially. Limits are eight cases, 36 slots, four attempts and 400 events per recording. It starts no graph, model, publication, trigger or external write. Each completed triple checkpoints progress. Send `stop` with the benchmark key to freeze an unfinished report. A late checkpoint cannot undo cancellation. Inspect each regression, first-round passes, passes on every round and missing observations. Model identity is unverified. This exercise supplies no live qualification.
4. Inspect the latest assessment per attempt. A single example is a hypothesis. Use `confirm` or `reject` with the observed `cause_id` and a non-sensitive reason code. Changed evidence requires a new decision. A `handoff` takes a confirmed cause, benchmark key, identical cases and threshold. The server rechecks the target, at least one independent control, complete costs and effort, the fix and candidate passes. The receipt identifies the proposed change and sources for separate graph review. A person must prepare the change, review a separate PR and decide on release.
5. After explicitly pinning another active version, reopen the earlier cause. Follow-up considers up to eight recent runs created since the pin and eligible assessments of new production tasks. Missing observations cannot establish improvement. A rollout or a short sample cannot establish pilot benefit.
