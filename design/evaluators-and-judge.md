# Team evaluators and the LLM judge

A mandatory checker decides whether a candidate satisfies a measurable rule. A judge can review a separate question about a finished production run. Neither role can approve an Inbox item, publish a change or change the default release.

The [review commands](run-review.md#configurable-judge) select a judge independently of the graph executor. The API freezes the ordinary agent configuration, checks the namespace policy and worker inventory, and reserves the submission before sending evidence. The graph compiler and production harness selection are unchanged. Installation owners supply a trusted judge peer and register the harness turns it can isolate.

## One agent definition

[AgentNodeSpec.freeze](../src/kora/protocols/agent_node.py) takes the ordinary IR `AgentConfig`, an explicit provider, limits and resource pins. A canonical JSON snapshot preserves every configuration field, including the prompt, system appendix and output schema. Reading `spec.agent` reconstructs an independent value. The settings digest covers the snapshot, provider, pins and limits. The engine requires a model and defaults to a read-only sandbox, plan mode, no agent egress and an empty tool grant.

[JudgeProfile.bind](../src/kora/engine/judge.py) derives the harness, model and settings digest from that snapshot. A conflicting profile fails validation. Older three-field profiles still deserialize and remain usable for historical judgments and calibration. Dispatch requires the bound form. A changed profile or rubric requires fresh calibration.

[Preflight](../src/kora/engine/agent_node_config.py) distinguishes three decisions.

1. Discovery must identify one harness provider by its registered name. Adding a harness requires no judge schema change.
2. The node declares an exact harness, model and provider. Its skill names must match the ordered SHA-256 pins. An MCP declaration contains only a logical server name, transport and implementation digest. The snapshot pins the full canonical `tools/list` digest and an explicit list of allowed tools.
3. The installation supplies authorized worker profiles. One worker must support the entire request, including its workspace, policy, optional fields, limits and every resource. Profiles cannot pool capabilities. An unsupported option, resource drift or missing model stops dispatch. No fallback changes a requested setting.

A worker must derive the advertised skills from verified bytes and MCP capabilities from a complete manifest and independently approved read-only credentials. The engine ignores `readOnlyHint` for authorization. Recheck pins at launch and stop using a server on manifest drift. This contract grants only explicit tool names. Wildcards, argument patterns, unpinned native MCP and trusted repository configuration are refused.

## Judge authority and limits

The installation supplies `JudgePolicy` independently of the graph and the executor. The default grants no providers, evidence sources, tools, MCP servers or subagents. For each namespace, opt in to the exact provider triple and evidence classes, grant individual read tools, pin each MCP server and allow each named helper. The judge runs in an empty local read-only workspace with plan permissions and no direct egress. Write tools, shell, repository access, environment injection, hooks and inherited credentials are unavailable.

A helper uses its parent's target and a declared subset of the parent's read tools. The IR supports one level of delegation. Helpers receive no MCP grants or delegation rights. The worker uses one `AgentBudget` per job. Each step reserves tokens, a step and a parallel slot before work. Finish or cancellation releases the slot. The worker must enforce the granted token ceiling and time remaining to the shared deadline. A price estimate cannot extend those limits.

## Configuring the installation

Set `KORA_JUDGE_CONFIG` at server startup to a JSON object of at most 64 KiB. Use internal namespace IDs as keys in `policies`. An absent policy grants nothing. Each policy has the [JudgePolicy](../src/kora/engine/agent_node_config.py) fields. A minimal Personal configuration for a separately installed local peer looks like this.

```json
{
  "socket": "/absolute/private/kora-judge.sock",
  "policies": {
    "NAMESPACE_ID": {
      "targets": [{"harness": "claude", "model": "claude-sonnet-5-5", "provider": "anthropic"}],
      "sources": ["log"]
    }
  }
}
```

Personal sends HTTP POST requests to `/judge` over that private Unix socket. Secure the socket and its directory against other users. Team uses a public HTTPS `url` in place of `socket` and a separate `KORA_JUDGE_TOKEN` bearer credential. The [transport](../src/kora/api/review_judge.py) checks DNS addresses, pins the connection, preserves TLS host verification and rejects redirects, compressed responses and replies over 16 KiB. Both modes reject simultaneous configuration of the legacy quote judge. The judge peer gets no executor credential, run token, checkout or Inbox capability.

The [adapter](../src/kora/api/judge_worker.py) first posts `operation=inventory`, `namespace_id` and the requested `target`. Return an [Inventory](../src/kora/engine/judge_runtime.py) with registered harness names, worker profiles and complete MCP manifests keyed by server name. An installation can register Codex, Pi, Claude Code or another harness. Register only exact targets with an isolated read-only driver. Include supported optional fields such as `system_prompt_append`, `effort`, `temperature` and `output_schema` explicitly. Derive skill pins from installed bytes. For each server advertise only independently authorized read-only tools and verify the implementation digest and full manifest again at use.

After admission the adapter posts a `Submission` carrying the frozen job, evidence request, both digests and a stable delivery ID. Return a `WorkerReply` bound to that delivery, worker and actual target with aggregate usage. The [worker runtime](../src/kora/engine/judge_runtime.py) maps exact targets to installed turn drivers. It rechecks the inventory and skill bytes, runs each named helper once in order and supplies their cited observations to the final turn. Tokens are split evenly, with the remainder reserved for the final turn. Each driver must enforce its step grant, disable native delegation and stop on cancellation. Reject unsupported fields when registering the worker. The API never retries a submission at a different worker.

## Step data permissions

[Saved step judging](run-review.md#save-an-ai-judge-for-a-step) has two independent controls. The installation offers sources. Each operator then chooses which ones to send for a particular version. The graph can supply the question and cannot enable sending. The three installation modes are mutually exclusive.

- For Personal with `KORA_PERSONAL_JUDGE=1`, the destination is the primary local client. Both sources are available. Each selected source must fit in 2,048 UTF-8 bytes including its JSON wrapper. The [Personal limits](run-review.md#optional-ci-quote-judge) allow one call of up to 30 seconds and at most 32,768 reported tokens including at most 512 output tokens. Each call uses the [existing client permissions](trust.md#installed-execution) and subscription. The adapter requires a literal quote from the selected fact. When both are selected, it checks `quote` against the output and `input_quote` against the inputs.
- For the [HTTPS adapter](run-review.md#optional-ci-quote-judge), `KORA_REVIEW_JUDGE_STEP_DATA` defaults to `none`. Set it to `output`, `input` or `both` only after approving that service for the corresponding complete data. Supply the usual URL, model and token. The response must bind the request digest and cite the selected facts.
- For `KORA_JUDGE_CONFIG`, grant `step_output` or `step_input` or both in the namespace policy's `sources`. The first listed target receives the selected facts. The API applies the namespace policy and checks current worker inventory before submission. It then rechecks the recording, operator and saved selection. The peer checks its own policy. The job requests no tools, helpers, skills, network access or MCP servers. It allows one step and at most 4,096 tokens and ten seconds within the policy limits.

These two sources belong only to judge evidence. Deterministic evaluators and the separate `judge` action cannot use them to request raw step data. Existing grants for checks, events, excerpts or diffs do not include step inputs or outputs.

## Team checks

[EvaluatorSpec](../src/kora/engine/team_evaluator.py) binds a logical step name, version, installation-approved package SHA-256, required evidence classes, input and time limits and distinct controls. [EvaluatorWorker](../src/kora/protocols/evaluator.py) is the adapter boundary for the deterministic step worker. The worker resolves authorized evidence by digest, isolates the installed checker from candidate changes, enforces limits and cancellation, and returns a receipt bound to the complete task digest. The control plane sends references only. It never imports checker code or sends expected control labels to the worker.

Registration runs the existing `audit_checker` through that same worker. Controls must exercise all four outcomes. Any mismatch disqualifies the evaluator. An unavailable step or invalid receipt during registration aborts the audit, even on a control expecting an error.

| Outcome | Effect on review |
| --- | --- |
| `pass` | Permit the separate rubric check if evidence is available. |
| `fail` | Block the candidate regardless of a favorable verdict. |
| `incomplete` | Report missing evidence without scoring it as a defect. |
| `error` | Report a checker failure separately from the candidate. |

## Evidence and repeat delivery

[JudgeDispatch](../src/kora/engine/judge_dispatch.py) reads current access and evidence through the caller's authorized reader before dispatch and again before returning a verdict. The reader must check retention and permissions at the source. Only finished production runs are eligible. Foreign, expired, blind or inaccessible evidence returns `unavailable` before revealing even a failing check or checker error. The worker receives the rubric and confirmed required facts in a separate request. The existing judgment validator checks the request digest and literal citations. [Assessment](../src/kora/engine/judge_calibration.py) keeps uncalibrated results separate and preserves the mandatory check.

Before requesting worker inventory, the review API checks the retained input and verified result for the selected step. It requires a complete journal with exactly one matching success event for that attempt. The `event` source supplies the event kind and `check` supplies a passing checker identifier. A custom review rule identifies the checker by its digest. The optional `log` source is limited to a checked CI answer with a literal quote from the fixed [CI phrase list](../src/kora/api/review_judge.py). Only the checked synthetic checkout edit can supply `diff`. Preflight checks whether any outcome allowed by the pinned rule can pass the mandatory check and supply every requested fact. It uses the same evidence filters as dispatch. If no outcome qualifies, even for an event-only criterion, it returns `insufficient_evidence` before worker discovery. It never reports the matching outcome. Dispatch still requires the operator's explicit expected outcome and a passing check.

Production, judge and evaluator jobs carry separate origins. The judge reserves a key over namespace, run, rubric version, settings digest and caller key before submission. A retry with the same request reuses a validated reply. Changed evidence, an in-flight attempt, lost response or exhausted ledger returns `unavailable` without resubmission. The offline engine ledger is bounded and process-local. The [review API](../src/kora/api/judge_actions.py) commits an unavailable receipt in the existing run review table under a reserved key derived from the delivery digest. A second private key marks the first submission for that run, rubric version and settings. Both expire with the recording. The database primary key arbitrates concurrent submissions across API instances. The API conditionally replaces the pending receipt after validating usage, citations and current access. It never resubmits an uncertain delivery. The peer must preserve the delivery ID and prevent retries behind its own provider boundary.

Blind calibration uses the first submitted human label and the validated model label. The peer never sees the human label. The API checks each source, full rubric digest, settings and adapter before computing agreement. Each blind sample must still match the first submission marker by command digest and expiry. A held-out assessment is a read-time projection. It never rewrites a saved verdict, changes a mandatory check or promotes a release.

## Offline evidence

The [recorded run](../tests/engine/test_judge_dispatch.py) selects a Codex executor with a pinned writable checkout and a Claude judge with a pinned review skill, read-only CI log MCP and a quote-checking helper. The [worker audit](../tests/engine/test_team_evaluator.py) runs checkout controls in a separate process, including false repairs, missing trials and checker failure. [Preflight tests](../tests/engine/test_agent_node_config.py) cover denied options and resources, budget exhaustion and future registered harnesses. The [adapter tests](../tests/api/test_judge_worker.py) exercise all three harness targets through a Unix socket and a recorded HTTPS transport. The [review tests](../tests/api/test_judge_actions.py) check reservations across API restarts, cancellations, drift, calibration and client parity. No paid calls or real provider binaries are involved. The supported peer protocol requires a separately installed worker with native turn drivers. External isolation, provider behavior and provider-side billing remain unqualified.
