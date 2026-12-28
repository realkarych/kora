# Offline case comparison and recurring causes

The [run review API](run-review.md) applies these functions to saved recordings. These internal engine functions analyze supplied observations for the [planned evaluation workflow](evals.md#planned-execution). They have no storage, provider, scheduler, publication or release access. The existing saved-run comparison and recorded support classifier keep their own admission and verification rules.

## Reviewed examples

[CaseDraft and ReviewedCase](../src/kora/engine/eval_cases.py) identify the source task, run, graph version and pre-decision conditions. The revision must be a nonzero 40- or 64-digit hexadecimal Git commit ID. Digests pin the sanitized fixture and environment. The records accept bounded references and a closed set of decisions. They have no fields for raw input, patches, logs or credentials. Common credential forms are rejected even in references.

Only a reviewed case carries an expected decision, label revision, partition, sanitization outcome and reviewer. The curator must actually inspect the fixture and remove sensitive content. A digest cannot establish that review, access, retention or reproducibility are still valid. An integrating service must check them before use.

## One plan and one checker

[Benchmark](../src/kora/engine/eval_benchmark.py) requires one task class, one partition and distinct tasks. An optional removal of a step is relative to the current graph. The plan records the mode, checker, cases, variant settings, repetitions, isolation, limits and optional price estimate. It counts planned executions with and without a model separately. Six cases with three variants and two rounds produce 36 trials. A single plain rule accounts for 12. Actual model calls and judge calls are separate observations.

Trial inputs omit labels, the source outcome, reviewer and other examples. A trusted collector binds each observation to the plan fingerprint, checker and exact trial input. The fingerprint identifies the internal plan and supplies no authorization. A recorded response cannot be relabeled as a fresh trial. The engine consumes independent check outcomes. The caller owns verification of the underlying evidence and enforcement of side-effect isolation, profile compatibility, concurrency, time and event limits. A suggested next batch assumes the preceding batch has drained. Cancellation or an observed overrun ends batch suggestions and preserves partial results.

A pass needs the expected action, a passing mandatory check and evidence that the real defect remains visible. Each variant reports the fraction of all planned trials passed, the fraction of cases passing on the first round and the fraction passing every round. Missing evidence stays in the denominators. Pairwise changes exclude incomplete pairs. [Costs](../src/kora/engine/eval_costs.py) use disjoint per-observation amounts for execution, verification, judging, improvement and experiment overhead. Attribute each expense once. Unknown amounts retain known subtotals and leave the total unavailable. Active human minutes are separate from elapsed time.

The advisory comparison withholds a choice on incomplete evidence. A variant that masks a defect or solves only refusals cannot win. A unique recommendation must cover every slot passed by any variant and use no more human time or money than each other eligible option. Tradeoffs and ties remain visible. This describes the submitted sample and never changes a release.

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
