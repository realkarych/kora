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

[Recurring causes](../src/kora/engine/eval_causes.py) groups production evidence by task class, graph version, step and normalized reason code. The outcome belongs to the attempt. One run may include a failed attempt and a later success with manual rework. Repeated delivery of the same attempt contributes once per group. Multiple reasons can share one attempt, so group totals must not be added across groups. The default threshold is two distinct tasks. A caller may inspect a single serious case explicitly.

A human confirmation, one matching reviewed example, independent controls and a pinned checker are required for a graph change proposal. The supported proposals narrow the flaky-test edit schema or revise the CI decision quote prompt. The comparison must reproduce the target failure, fix it and pass every control on every candidate repeat with complete evidence. This is evidence for a separate graph review. The graph diff, permissions, independent review, draft PR and release remain outside this module.

After pinning, only fresh production tasks of the matching class, step, cause and version count. A confirmed recurrence takes precedence over unknown observations for the same task. Otherwise any missing result keeps that task incomplete, even alongside a negative check. The report distinguishes this from having no observations and from a complete set of negative checks. A finite sample cannot establish permanent elimination.
