# Review a saved run

Open **Task waits and process review** on the current run in Console. An engineer can see what is waiting, who can act and which observations support the diagnosis. A graph author can open another run from the version sample, evaluate a retained result, export a draft, compare recordings and review a suspected cause. Publication approvals stay in Inbox. See the [CI walkthrough](../examples/ci-decision/README.md#review-a-recorded-answer) and [view definitions](console-workflow-views.md).

## One run, two operations

| HTTP under `/api/v1/namespaces/{ns}/runs/{run}/review` | CLI with `--namespace NS --json` | Operating MCP tool |
| --- | --- | --- |
| GET returns `RunReview` | `kora eval review RUN` | `kora_run_review(namespace, run_id)` |
| POST accepts `ReviewCommand` and returns `ReviewReceipt` | `kora eval review RUN --action` reads JSON on stdin | `kora_run_review(namespace, run_id, command)` |

The server publishes the [wire types](../src/kora/models/run_review.py) in OpenAPI when saved results are available. The same-origin Console route uses the session and requires CSRF protection on POST. Reads take at most five seconds. Commands allow up to 64 KiB of JSON and a 512 KiB response. Reads neither call a provider nor write data.

The POST deadline starts at five seconds, or 12 seconds with a benchmark provider or the opt-in Personal judge, or 15 seconds with a configurable judge installation. A configurable installation takes precedence over a benchmark provider. Only an assessment dispatching to the Personal judge extends the deadline to 35 seconds in total, including time already spent reading and checking the request. Replays, opt-outs, insufficient evidence before dispatch and other actions keep the initial deadline. The final access and expiry checks still apply.

CLI and operating MCP use the Python transport. Over loopback `127.0.0.1` (HTTP or HTTPS), an `assess` command gets a 40-second default unless it specifies `judge=false`. Omitting `judge` can invoke a saved step preference. Local Personal TLS and loopback Team share `127.0.0.1`, and clients do not inspect tokens or add preflight requests to distinguish them; the server still enforces Personal, Team, and remote HTTPS budgets independently. Remote HTTPS origins keep the 15-second default, as do GET and other actions. An explicit caller deadline always wins. See the [Console deadlines](console.md#reviewing-a-saved-run) for browser requests.

Read permission exposes [timings](run-analytics.md) and cost coverage for the selected run and up to seven recent production peers of the same version. Each journal covers at most 400 events. An open wait has no known end. The sum of work across branches can exceed elapsed time. Transcript access also exposes up to 16 recent retained entries for the selected run and groups derived from the sample. The API rechecks authority before delivery.

Every command requires Operator and transcript access. Use a stable, non-sensitive `key` and an `operation` object. A saved key binds the actor and full command to the selected run. Retry an uncertain request unchanged. Changing the payload under a saved key conflicts. A different key requests new work. The case export action `draft` and both comparison previews (`preview` and `matrix_preview`) leave no saved entry. The separate `graph_draft` action saves its receipt.

When retrying a recorded `matrix_run` after an upgrade, leave `limits.max_attempts` omitted if you omitted it originally. Kora checks the saved request against both the current default of 64 attempts and the previous default of four. An explicit limit must match the saved value. The CLI and MCP preserve omitted limits.

Only finished production recordings with a known, live retention snapshot qualify. Drafting, assessment and comparison require complete saved inputs within 16 KiB per recording. The API checks the persisted trigger, version and evaluation or experiment links. It excludes reruns, trial versions and unrecognized origins. Every source must belong to the authorized namespace. Derived records expire with the earliest applicable transcript or artifact deadline across all sources. See [storage](data.md#ordering-and-migration).

If an earlier recording places a claim before its queue entry, the review returns `API003` with a `run_id` finding about event order. Ask the operator to inspect events for that version. Review never reorders observations by timestamp or changes stored evidence to produce a timing estimate.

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

An ordinary production graph keeps its review rule even if its name matches a learning example. The old untyped learning records and the dedicated learning graphs without a review rule remain outside the production sample. Evaluation, experiment, rerun and reserved improvement requests never become production evidence by declaring a rule. The configurable judge is offered only for reviewable runs with a configured target and evidence policy. Preflight checks the selected evidence separately.

With exactly one Personal `node.evaluate` and no explicit rule, review selects that step's `outcome` automatically. The task is `evaluator`, the baseline is `fail`, and `fail` and `incomplete` count as refusals. Use `pass`, `fail` or `incomplete` as the expected outcome. An evaluator error cannot pass this check. For example, a graph may correctly return `incomplete` on a sample of 99 measurements. Its assessment then passes against an independently reviewed expectation of `incomplete`. The worker ran the version's pinned module when producing the recording. Review never loads or executes the module. Declare an explicit rule when several evaluators exist or to distinguish related tasks.

## Evaluate and curate

Read `can_review` before submitting a command. It requires an eligible recording, operator and transcript access, a usable rule and retained inputs within 16 KiB. In the absence of an explicit rule or evaluator, the two example checkers recognize a single agent with compatible required output fields and matching inputs. Sharing a graph name or returning unrelated string labels in a field called `next_action` does not select a checker. Use `Review` to declare a different meaning for the same field. For custom rules and renamed built-ins, eligible operators receive the allowed `outcomes` and a `checker` ID or rule digest. Use it to recognize CI and checkout checks even after a rename. The original built-ins on their original graph names retain the previous response shape. If the inputs or the expected outcome are incompatible, the error describes the matched check, even when the graph has the name of a different example. For example, pipe the following JSON into `kora eval review RUN --action --namespace default --json` or supply it as the `command` for `kora_run_review`.

```json
{"key":"parcel-17-check","operation":{"action":"assess","task_id":"parcel-17","expected":"customs"}}
```

- `assess` takes a stable task reference, an expected behavior and optional `judge`. For `ci_decision`, check the action and a nonempty literal quote in the saved log. For either exact synthetic [checkout input](../src/kora/api/review_checks.py) (the recorded failure or the four-second boundary case), use `change` and check the saved edit on ordinary, missing and stale updates. A fixed sleep fails even if every ordinary run passes. No submitted code executes. A run's completion, its mandatory check and its advisory judgment remain separate.
- `draft` takes `case_id`, `task_id`, `revision` and `source`. It returns identifiers, digests and the custom review rule, when present, with `reproducible=false`. Inspect the fixture, verify the revision and remove sensitive content before adding a [reviewed example](../src/kora/protocols/eval_cases.py) to Git. Record the partition, reviewer, label revision, expected behavior and sanitization outcome. The curator attests to reproducibility. The API checks live recordings against the supplied pins. It cannot certify Git review or fetch an arbitrary repository.

To reuse a Git case, keep the draft pins and rule intact, add the reviewed fields and set `reproducible=true` only after verification. Supply the document as `operation.example` on `assess`, with matching `task_id` and `expected`. The selected run may be the source or a new production recording with identical inputs and rule. Both sources must still be accessible and retained. Use the same example for `preview` and `benchmark`. Renaming the graph does not change the rule. Changing any part of the rule requires a new comparison with matching pins.

## Save an AI judge for a step

On an eligible recording with a versioned rule, GET returns `judge_settings` for the current operator. The step, destination, allowed data and revision come from the server. In [Console](console.md), turn on **AI judge**, select **Step output**, **Step inputs** or both, check the question and choose **Save AI judge**. Saving is free of model calls. The setting applies to that operator's assessments on this version, including assessments of other recordings. It starts off for another user or version. Running a graph never triggers an assessment.

A graph can set `Review(criterion="Does the selected route meet the delivery requirements?", ...)`. This question travels with the rule, including case exports. Keep it free of private data. Otherwise supply a question when enabling the judge. Use one printable line of 1–512 characters with at least one non-space character.

For HTTP, CLI or MCP, use the same review operation as above. Replace `REVISION` with the 64-character lowercase hexadecimal value from the latest GET. Send `criterion: null` if the graph supplies the question.

```json
{"key":"parcel-options","operation":{"action":"judge_settings","revision":"REVISION","enabled":true,"include_output":true,"include_input":false,"criterion":"Does the route match the delivery policy?"}}
```

Read `judge_settings` from the receipt. To switch off, submit a fresh key and current revision with all three booleans false and a null question. This clears the operator's question. The server checks the revision under the graph lock. A conflicting edit, superseded replay or changed destination requires another GET. The [stored preference](data.md) binds the operator, namespace, graph version, rule, execution contract and installed policy. A version or policy change cannot transfer consent to a different destination.

For subsequent `assess` commands, omit `judge` to use the saved choice. Console includes `judge_revision` to refuse stale forms. A client can instead pass `judge: false` to skip one judgment, or `judge: true` to request it under the active setting. New keys distinguish an explicit skip from an omitted flag. Older reservations where both commands had the same digest continue to replay the original assessment. A true flag alone grants no access to step data. Use the same key and payload for a retry. The API stores the initial assessment before calling a provider, so a retry cannot spend again. A check that fails, errors or lacks evidence never sends the selected data.

The [step judge](../src/kora/api/judge_step.py) matches the verified checker, assessment, attempt and unique success event in a complete journal. Before submitting and after the response it rechecks the reservation, retention of both the run and any source example, and the saved preference. A verdict is withheld if the evidence has changed. It takes the whole verified output as `step_output`, and reconstructs only declared [input ports](../src/kora/api/judge_inputs.py) as `step_input` from retained parameters and verified producer bindings. Selecting an entire object includes every field in that object. Project sensitive data out of the graph input before enabling this option. The input path accepts 1–32 structured ports and up to eight distinct upstream artifacts. Unsupported bindings or unavailable data stop delivery.

Each selected source must fit in 2,048 UTF-8 bytes including the canonical JSON wrapper (`output` or `inputs`). Kora sends all selected sources together. Oversized data yields `insufficient_evidence` without truncation or a call. The request includes the question, run, event and attempt references and digests. Prompts, transcripts, unrelated parameters, other step results and the expected label are never added separately. A judgment is advisory and keeps `needs_human_review=true`. Review history records the revision, available usage and event reference. It omits the submitted data and free-form reply.

[Installation settings](evaluators-and-judge.md#step-data-permissions) bound the available choices. The [built-in CI quote check](#optional-ci-quote-judge) retains its separate one-shot filter.

## Configurable judge

Use the same review POST, `kora eval review RUN --namespace NS --action --json` on stdin or `kora_run_review` with a command. Check `configurable_judge` in the read response. An administrator must [install a peer and authorize the namespace](evaluators-and-judge.md#configuring-the-installation). The [definition](../src/kora/models/judge.py) accepts the ordinary [AgentConfig](../src/kora/ir/config.py) alongside its provider, limits, resource pins and rubric. Supply the whole definition on every command. For example, start with a preflight on a retained CI decision.

```json
{
  "key": "quote-1",
  "operation": {
    "action": "judge_preflight",
    "definition": {
      "agent": {
        "harness": "claude",
        "model": "claude-sonnet-5-5",
        "workspace": {"repo": "local"},
        "prompt": "Evaluate only the cited evidence."
      },
      "provider": "anthropic",
      "limits": {"tokens": 4096, "steps": 1, "seconds": 10, "parallelism": 1},
      "rubric": {
        "owner": "ci",
        "version": "cause.v1",
        "criterion": {
          "id": "cause",
          "question": "Does the quote explain the cause of the failure?",
          "required_sources": ["log"],
          "impact": "human_review"
        }
      }
    }
  }
}
```

1. `judge_preflight` checks the policy, retained evidence sources and current worker inventory without sending run evidence, spending model tokens or writing a review. Inspect `judge.status`, `reason` and `settings_digest`. No option, model or resource is silently substituted. A missing or unauthorized recording returns `unavailable`. A source absent from the verified recording produces `insufficient_evidence` before worker discovery. For a field rule, ask for `check` or `event`. A passing field check supplies a rule digest and verdict. The successful attempt event supplies its status. Arbitrary inputs, labels and surrounding text stay private.
2. For a skill, put its name in `agent.skills` and its matching `{name, sha256}` pin in the ordered `definition.skills` array. Use only logical bindings in `agent.mcp_servers`, for example `{"ci_logs":{"type":"http","digest":"sha256:…"}}`. Supply `name`, `transport`, bare `digest`, `tools_list_sha256` and an explicit `tools` list in each `definition.mcp_servers` pin. A named `agent.subagents` entry needs a description, prompt and explicit subset of `agent.tool_policy.allow`. Reserve a step per helper plus one for the judge.
3. Change the action to `judge` and add `expected` beside `definition`, for example `"expected":"get_upstream_log"`. Only a passing check can reach a worker. The API selects requested facts from the filtered CI log, successful attempt event, passing check and checked synthetic checkout edit. Missing required facts yield `insufficient_evidence`. No raw transcript is sent. The result in `entry.judgment` includes citations by event ID, a provisional label, an explicit `uncalibrated` flag and separate `usage.origin="judge"`. Unknown pricing blocks calibrated use. Retrying the same key, rubric version and settings on the same run reuses the reservation. A changed rubric version or settings digest can spend again even with the same key.
4. For blind calibration include `blind_label` on each sample's first `judge` request. Choose `supports`, `does_not_support` or `insufficient_evidence` before seeing the model verdict. Then use `judge_calibrate` with the same definition and a `samples` array of up to 16 distinct `{run_id, key}` pairs. Use the first sample as the route run. The report requires all three labels, exact agreement and zero false passes or fails. It reports disagreements without running the model. To apply it to another saved judgment, use that held-out run as the route run and set `target_key` to its judge key. A negative verdict on a human-review criterion yields `needs_human_review`. The report expires with its earliest source.

## Optional CI quote judge

The server defaults to disabled. Personal can opt in at startup with `KORA_PERSONAL_JUDGE=1`. The [local adapter](../src/kora/standalone/personal_judge.py) runs the primary subscription client once in a scratch directory with the filtered CI evidence below. Kora supplies no registered checkout and requests no MCP access. The prompt asks the client to avoid tools. Claude Code runs in read-only mode with only structured output enabled. Codex and Pi retain their [personal tool permissions](trust.md#trusted-personal-coding). Kora requires a literal citation and reported token usage and records the returned model. The turn has 30 seconds. Kora accepts at most 32,768 reported tokens in total, including cached input and cache creation, with at most 512 output tokens. These checks apply to the reply and do not cap subscription charges. A timeout leaves the judge unavailable. Kora never retries the call automatically. Each CI assessment still requires `judge=true`. The same single-call limit and replay rules apply. Personal refuses simultaneous local and HTTPS configuration.

To enable the narrow HTTPS adapter set all three server variables `KORA_REVIEW_JUDGE_URL`, `KORA_REVIEW_JUDGE_MODEL` and `KORA_REVIEW_JUDGE_TOKEN`. Use a trusted public HTTPS endpoint without user information, query or fragment. The token must contain 8 to 4,096 visible ASCII characters. The API registers it for diagnostic masking while serving. Each call resolves the configured host and refuses the entire answer if it includes a non-public address. The connection uses a checked IP while preserving the original authority for the Host header and TLS verification. Redirects and environment proxies are disabled. This configuration by itself allows only the CI quote judge. One call can run at a time per API instance. The server reserves the key before calling so an interrupted assessment stays unavailable on replay.

The [adapter](../src/kora/api/review_judge.py) sends a bearer-authenticated JSON request containing `model`, `request_digest`, `request` and `max_output_tokens=512`. For the CI quote judge, the [request](../src/kora/engine/judge.py) contains the versioned question, run and event references, a checked action, an allowlisted literal quote and confirmed phrases from the synthetic log. Arbitrary log text, prompts, transcripts, tools, credentials from the run and case labels are excluded. An unavailable provider takes precedence over a failed check. Failed checks never call the judge.

The endpoint returns uncompressed `application/json` containing `JudgeReply` with the same digest, a typed verdict with rationale and citations, token counts and optional cost in microdollars. The API limits the response to 16 KiB, three seconds and 4,096 total reported tokens. It checks citations against the submitted facts and discards free text. The stored label, event reference, profile and usage support human review. This rubric is uncalibrated. It cannot turn a failure into a pass or approve a release.

## Compare and follow up

For a [matrix of recorded or live variants](eval-analysis.md#compare-models-on-one-pinned-version), use `matrix_preview` and `matrix_run`. Recorded matrices read the step selected by the pinned review rule. Live inference requires explicit spend authorization and a configured profile. An isolated single-agent graph can use an explicit `Review`, including one on a named input carrying all of `$params`. Both versions must belong to the same graph and share the exact rule. Kora checks each version's parameter and output schemas. The isolated CI and synthetic checkout fixtures also remain supported. The paired comparison below supplies evidence for graph changes.

1. Submit `preview` with a `cases` array of reviewed `example` and `candidate_run_id` pairs. The first example anchors the route. Use distinct tasks in one partition and two pinned graph versions. Each pair needs matching inputs. Supply optional `human_minutes` in code, baseline and candidate order. Add up to two further rounds per case using `additional` with fresh recording IDs for both versions and optional effort. Every case needs the same number of rounds.
2. Check the plan digest, counts and recorded costs. An optional `soft_usd` is a canonical decimal string. Missing prices leave `usd_estimate` null and retain a known subtotal. A `benchmark` request must repeat the cases and threshold with the preview digest. Unknown or excessive cost requires explicit `accept_unknown_or_over=true`.
3. The [recorded comparison](eval-analysis.md) checks a plain rule and two saved outputs sequentially. A comparison allows up to eight cases and 36 slots. Each recording can contain up to 64 attempts and 400 events. The comparison starts no graph, model, publication, trigger or external write. Each completed triple checkpoints progress. Send `stop` with the benchmark key to freeze an unfinished report. A late checkpoint cannot undo cancellation. Inspect each regression, first-round passes, passes on every round and missing observations. Model identity is unverified. This exercise supplies no live qualification.

If a saved result becomes unavailable during comparison, the command returns HTTP 503 (`API011`) even when a parallel trial cannot save progress. Session and authorization refusals still take precedence. A matrix keeps completed observations and reports `failed`. A paired benchmark keeps completed triples and reports `cancelled` with reason `result_unavailable`. If a concurrent `stop` already saved a cancellation, that report stays intact.

The server bounds the final checkpoint attempt within the remaining request time. Replay the same command and key to read the saved report without repeating any work. If the writer was blocked and the report still says `running`, use `stop` once storage is available.

## Review a recurring cause and draft a graph change

Use the same review endpoint, CLI command and MCP tool above. The [command models](../src/kora/models/improvement.py) reject extra fields. Each action needs a separate request key. The [offline scenario](../tests/api/test_improvement_routes.py) exercises the complete sequence with a CI quote failure, a manual correction and two rounds of controls.

1. Inspect the latest assessment per attempt. Use `remark` to record a review signal on a completed production attempt, including a successful run. Supply `task_id`, `attempt_id`, a short non-sensitive `reason` code and an optional `intervention_id` for manual rework. The server obtains the step and outcome from the journal. Keep the task ID stable across retries and use different IDs for independent incidents. The dedicated learning graphs and runs keyed under `kora/improvement/` cannot contribute production evidence.
2. Read `causes`. Check the affected tasks, attempts, interventions, reworked runs and exact `allowed_changes`. A finding with `owner=graph_owner` and a `refusal_reason` calls for investigation by the graph owner. Generic remarks are available even if the graph has no built-in assessment. Use `confirm` or `reject` with the observed `cause_id` and a reason code. Confirmation applies only to the current evidence.
3. Keep the current default explicitly pinned while a human prepares a separate candidate version and recordings under the [bounded edit rules](eval-analysis.md#bounded-graph-changes). Use the target run as the route anchor. Curate a target and at least one independent control and request a `preview` as above. Then send `propose` with `cause_id`, `kind`, `cases`, the same optional `soft_usd` and the preview's `plan_digest`. The default `min_tasks` is two. Supply `severe_reason` explicitly to escalate a single serious case. Save the proposal key. For a declared field rule on a single agent and a confirmed `wrong_action`, select `prompt_revision` explicitly. Append one literal instruction on a new line of the candidate prompt. The proposal records the instruction digest. The review rule, execution contract and all other behavior must stay fixed.
4. Run `benchmark` with the same plan. A different reviewer with Operator, transcript and approval access sends `graph_draft` with `cause_id`, `proposal_key`, `benchmark_key`, identical `cases` and the same optional budget. The reviewer must differ from both the proposer and the person who confirmed the cause. Rejection, changed evidence or an incomplete replay prevents the draft. Each recording, including repeats and controls, must have a complete, readable history of at most 16 retained entries. The proposal checks that the target run has at most 14 entries after confirmation so the proposal and benchmark receipts fit before draft verification. If that check fails, no reservation is made. Select another eligible target and preview the plan again. The older `handoff` command only returns comparison evidence for built-in checkers. Use `propose` and `graph_draft` for a declared rule.
5. Inspect `entry.graph_draft`. It records a local draft for the graph with a proposed branch under `kora/improvement/`, the bounded edit and pinned proof. The API creates no Git ref, external PR, deployment or default pin. Keep a product repair on its own commit-bound Inbox and publisher path. A human reviews and publishes the graph change separately.

If you saved a proposal under the former four-attempt limit and still need to run `benchmark`, use the original proposer account, target run, cases, budget and plan digest. A new preview uses the current limit and produces a different digest. Kora accepts the old plan only for a matching retained proposal whose cause is still confirmed. Each recording must still fit the four-attempt limit, and the usual cost checks apply.

Once the benchmark has finished, even if it finished before the upgrade, the independent reviewer can submit `graph_draft` with the original keys, cases and budget. For built-in checkers, `handoff` can use the finished benchmark without a proposal. Both actions verify the exact plan digest under the original attempt limit and require the replayed report to match the saved benchmark.

For a built-in checker, Console cannot match a new preview to a finished benchmark saved under the former four-attempt limit. To prepare that comparison for review, send a new command with `action` set to `handoff` through `kora eval review RUN --namespace NS --action --json` or `kora_run_review`. Include the original `benchmark_key`, `cause_id`, `cases` and any `soft_usd` budget.

After explicitly pinning another active version, reopen the earlier cause. Follow-up considers up to eight recent runs since the pin. It excludes recordings listed as comparison sources in either version's retained review sample. The report distinguishes `no_observations` (no eligible observations), `incomplete` (unresolved evidence), `not_seen` (checked without recurrence) and `recurred`. When `rollback_recommended` is true, review the previous version and any explicitly pinned schedules. Kora leaves both unchanged.
