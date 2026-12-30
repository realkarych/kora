# Benchmarking reviewed cases and recurring causes

The [run review API](run-review.md) applies these functions to saved recordings and isolated live trials. These internal engine functions analyze supplied observations for the [planned evaluation workflow](evals.md#planned-execution). They have no storage, provider, scheduler, publication or release access. The existing saved-run comparison and recorded support classifier keep their own admission and verification rules.

## Reviewed examples

[CaseDraft and ReviewedCase](../src/kora/engine/eval_cases.py) identify the source task, run, graph version and pre-decision conditions. The revision must be a nonzero 40- or 64-digit hexadecimal Git commit ID. Digests pin the sanitized fixture and environment. The records accept bounded references. Custom drafts include the [versioned review rule](run-review.md#declare-a-review-rule) with a closed vocabulary for that task. Existing cases keep the built-in decision vocabulary and refusal meanings. They have no fields for raw input, patches, logs or credentials. Common credential forms are rejected even in references.

Only a reviewed case carries an expected decision, label revision, partition, sanitization outcome and reviewer. The curator must actually inspect the fixture and remove sensitive content. A digest cannot establish that review, access, retention or reproducibility are still valid. An integrating service must check them before use.

A custom checker is identified by the SHA-256 of the serialized `ReviewRule`, including its algorithm version, task, step, field, ordered labels, refusals and constant baseline. The same digest identifies the assessment and benchmark checker. The recording pins identify the graph and worker code that produced each output. This separation permits a candidate to change its implementation while keeping the criterion fixed. The service verifies both graph versions and the original example before scoring. Each source must be in the authorized namespace. Versions with verifiable matching rules can have different graph names. Legacy records without encoded version evidence still require the same graph identity.

## One plan and one checker

[Benchmark](../src/kora/engine/eval_benchmark.py) requires one task class, one partition and distinct tasks. An optional removal of a step is relative to the current graph. The plan records the mode, checker, cases, variant settings, repetitions, isolation, limits and optional price estimate. It counts planned executions with and without a model separately. Six cases with three variants and two rounds produce 36 trials. A single plain rule accounts for 12. Actual model calls and judge calls are separate observations.

Trial inputs omit labels, the source outcome, reviewer and other examples. A trusted collector binds each observation to the plan fingerprint, checker and exact trial input. The fingerprint identifies the internal plan and supplies no authorization. A recorded response cannot be relabeled as a fresh trial. The engine consumes independent check outcomes. The caller owns verification of the underlying evidence and enforcement of side-effect isolation, profile compatibility, concurrency, time and event limits. A suggested next batch assumes the preceding batch has drained. Cancellation or an observed overrun ends batch suggestions and preserves partial results.

A pass needs the expected action, a passing mandatory check and evidence that the real defect remains visible. Each variant reports the fraction of all planned trials passed, the fraction of cases passing on the first round and the fraction passing every round. Missing evidence stays in the denominators. Pairwise changes exclude incomplete pairs. [Costs](../src/kora/engine/eval_costs.py) use disjoint per-observation amounts for execution, verification, judging, improvement and experiment overhead. Attribute each expense once. Unknown amounts retain known subtotals and leave the total unavailable. Active human minutes are separate from elapsed time.

For a custom rule, the plain variant always predicts the declared baseline. The two other variants use the verified field from each recording, even when a later step publishes a report. An incorrect label is a regression if the current version was correct. For example, a candidate that changes a 500 ms limit to 600 ms can still reject a sample of 99 observations while incorrectly accepting 501 ms on a full sample. Both outcomes remain visible. A case marked `correct_refusal` must expect a declared refusal. The scorer also counts successful refusals in other source categories when deciding whether a variant solved anything else.

The advisory comparison withholds a choice on incomplete evidence. A variant that masks a defect or solves only refusals cannot win. A unique recommendation must cover every slot passed by any variant and use no more human time or money than each other eligible option. Tradeoffs and ties remain visible. This describes the submitted sample and never changes a release.

## Compare models on one pinned version

Use the existing run review POST, `kora eval review RUN --namespace NS --action --json` with JSON on stdin, or `kora_run_review(namespace, run_id, command)`. Each accepts the same [matrix command](../src/kora/models/live_benchmark.py) inside the review envelope with a stable key. The operator needs transcript access. The older recorded pair workflow remains available for cause handoff.

1. Send `matrix_preview` with `mode`, a list of reviewed `cases` and one to six `variants`. Each case must match a retained production run on the selected version. Put the selected run first. Use one partition, distinct tasks and no more than eight cases. The first graph variant is the baseline. Each variant has a unique `variant_id` and explicit `version_id`. Keep the version identical to measure a model change alone. Another active version of this graph can also be tested if it uses the same review rule. Set `plain=true` to include the declared constant baseline or the example’s built-in rule. At least two columns are required.
2. In `recorded` mode supply `recordings` for every graph column in case order, then repeat order within each case. Every slot needs a distinct retained production recording with the same inputs and the declared version. Model identity is unverified. In `live` mode supply a configured `profile` name for every graph column. The collector reads the reviewed inputs and never consults saved answers. Both modes accept optional per-slot `human_minutes` in the same order.
3. Review every preflight issue, the checker, estimated total, known subtotal and trial counts. Set `repeats` from one to six. The `limits` object can lower the ceilings of 36 trials, four attempts and 400 events per recording, ten seconds of execution and four concurrent trials. The default is sequential. Live inference uses one attempt and one response event per model slot. An optional `soft_usd` is a canonical decimal string. Subscription and missing prices leave the total null. A soft threshold signals a warning and cannot cap a provider invoice.
4. Send the unchanged operation with action `matrix_run` and the returned `plan_digest`. The digest binds the actor, server instance, profiles, deployments, case pins, checker, limits and preview. After a restart, preview again before requesting new work. Any incompatible cell blocks the whole run. Unknown or over-budget estimates require `accept_unknown_or_over=true`. Live execution additionally requires `authorize_spend=true`, even with a subscription. No inference occurs during preview.
5. Read the report through the same review GET or replay the original command and key. One matrix executes per API instance. Each completed trial checkpoints the scores and paired rows under the earliest source expiry. A separate `stop` action with `benchmark_key` freezes partial results and cancels local in-flight calls. A call already dispatched can still incur charges. An interrupted request may leave a running checkpoint. Stop it explicitly. Restart and replay never dispatch pending slots.

The [collector](../src/kora/api/live_benchmark.py) checks recorded outputs using the pinned review rule, including intermediate steps. Live trials support an explicit `ReviewRule` on a single structured agent as well as the CI decision and synthetic checkout checkers. Preflight verifies each stored execution contract and requires the same checker across all variants. The graph name does not select the checker. The agent must have a literal prompt and one required structured input bound to all of `$params`. Its input name can vary. Extra steps, tools, secrets, repository access and waits are unsupported.

The gateway receives the pinned prompt and output schema for that version. Its `data` field contains the reviewed parameter object with the original keys and nested JSON values. This includes the exact boundary fixture for a checkout trial when selected. An input that fails the version’s parameter schema blocks execution. A reply that violates the output schema fails the trial even if its decision label is correct. Valid replies use the same field, expected label and refusal rules as recordings.

The inference path has no scheduler, workspace, publication, production trigger, external write or Inbox operation. Only the configured inference call and internal review checkpoints occur. Unknown or absent observations stay in the quality denominator and produce unpaired rows. The USD Pareto frontier contains complete, priced, unmasked variants for which no other eligible point is at least as good on both measures and strictly better on one. It conveys no release authority.

### Configure isolated inference

The provider is disabled by default. Personal and Team servers accept `KORA_BENCHMARK_URL`, `KORA_BENCHMARK_TOKEN` and `KORA_BENCHMARK_PROFILES` together. Use a trusted public HTTPS inference gateway that enforces one tool-free turn, performs no writes and resolves immutable profile settings. The operator explicitly authorizes sending the graph prompt, output schema and reviewed fixture to that gateway. Review their contents before authorizing. The gateway must treat skills and instructions as versioned text references and must never execute them as code. The server exposes the profile catalog to eligible operators. For example,

```json
[
  {"name":"baseline","harness":"codex","model":"large","estimated_usd":"0.03"},
  {"name":"lean","harness":"pi","model":"small","effort":"low","instructions":"quote.v2","skills":["triage.v1"],"estimated_usd":"0.01"},
  {"name":"local-plan","harness":"claude","model":"standard","subscription":true}
]
```

The [adapter](../src/kora/api/benchmark_provider.py) uses the same checked HTTPS transport as the quote judge with a separate URL and bearer token. It posts `request_digest`, `request`, `tools=[]` and `max_output_tokens=512`. The request includes a fresh nonce, profile, version ID, deployment digest, prompt, data and output schema. It excludes the curator, expected action, source outcome and other cases. The gateway returns an uncompressed JSON object of at most 16 KiB containing the matching `request_digest`, `model`, `harness`, structured `output`, `input_tokens`, `output_tokens` and nullable `usd_estimate`. Each profile estimate is per trial. The report uses returned costs, total tokens including cached inputs, mean trial latency and separate active human minutes. Recorded latency uses the saved start and terminal events. Missing coverage leaves the corresponding value unknown.

## From a hypothesis to review

[Recurring causes](../src/kora/engine/eval_causes.py) groups production evidence by task class, graph version, step and normalized reason code. Three attempts to resolve one incident contribute one affected task. A later success with a recorded manual correction still counts. The [evidence reader](../src/kora/api/improvement_evidence.py) combines the latest check or judge assessment of an attempt with human remarks on the recorded terminal event. Repeated reports of one reason share an attempt. Several reasons can describe one attempt, so avoid summing groups.

A group starts as a hypothesis. Confirmation binds its exact observations and reviewer. A changed evidence set requires a new decision. The proposal threshold defaults to two distinct tasks and accepts two through eight in the bounded review sample. Only a single incident with an explicit severity reason may bypass that count. Human rejection blocks a draft even if the comparison finished. Unsupported causes remain visible with an owner role and a refusal reason. Neither a permission problem nor an unrecognized cause grants an agent a new capability.

### Bounded graph changes

The [catalog](../src/kora/engine/improvement_proposals.py) defines each permitted edit. A reviewer chooses a kind from the cause. The server determines the exact operation and value.

| Cause | Kind | Allowed graph change |
| --- | --- | --- |
| CI weak quote | `prompt_revision` | Append one literal instruction to copy supporting evidence |
| CI wrong action | `prompt_revision` | Prefer explicit assertion failures over a generic failure marker |
| CI wrong action | `skill_revision` | Remove the existing legacy triage skill reference |
| CI weak quote | `evaluator_rule_update` | Raise the graph's own minimum quote length from one to two characters |
| Flaky test fixed delay | `schema_narrowing` | Restrict the action to `wait_for_update` |

The server reads both saved graph identities under a 256 KiB limit per encoded pair of graph and execution contract. It applies the edit to a private copy and compares the entire result with the candidate, allowing a new source digest. Schema changes also require reconstructed output contracts. Unrelated changes to permissions, workspace, tools, paths, runtime or execution policy fail. These rules cover single-agent graphs. The evaluator rule is local to the graph's output validation. The independent benchmark checker stays pinned throughout.

The proposal binds a confirmed target, separately curated controls, both graph versions and IR digests, the verifier and the full preview digest. Controls need distinct task, run, case and fixture identities outside the affected tasks. The [draft operation](../src/kora/api/improvement_routes.py) requires an independent reviewer and replays the finished report. Every target repeat must demonstrate the same mandatory failure on the baseline and pass on the candidate. Every control must pass on both versions on every repeat. Missing evidence, effort or cost, changed cases, cancellation and regressions block handoff. An advisory judge finding alone cannot reproduce a mandatory failure.

The API serializes decisions on the graph and checks confirmation again before recording a proposal or draft. A retained reservation for each stage prevents duplicate work on the same task class, version, step and reason across request keys. The local graph PR draft has a dedicated branch name and typed edit. It cannot publish a product repair, enqueue work, grant permissions or change a default. Publishing and pinning remain manual. The [checkout learning example](../examples/flaky-test/learning/README.md) exercises the separate commit-bound publication path.

### Follow-up after a pin

Only fresh production tasks created since an explicit pin of a different active version count. Exclude the original tasks, recorded comparison runs and known control tasks. Match the task class, step and normalized cause. A recurrence outweighs unknown observations on the same task. Otherwise a missing result keeps that task incomplete, even alongside a negative check. A weak quote requires a supporting judge assessment to count as a checked negative. Unreviewed sessions provide no negative evidence.

A recurrence recommends returning to the previous version and reviewing explicitly pinned schedules. Both version IDs and the pin time accompany the result. No automatic rollback occurs. A finite sample cannot establish permanent elimination.
