# Team evaluators and the LLM judge

A mandatory checker decides whether a candidate satisfies a measurable rule. A judge can review a separate question about a finished production run. Neither role can approve an Inbox item, publish a change or change the default release.

This slice supplies engine and worker contracts and an offline rehearsal. The [existing graph compiler](../src/kora/ir/config.py), deployment selection, production harness adapters, persistence and HTTP, CLI and MCP operations retain their current behavior. The [capability roadmap](evals.md#1-skills-and-mcp-capabilities) covers deployment of skill bundles and MCP manifests.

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

Production, judge and evaluator jobs carry separate origins. The judge reserves a key over namespace, run, rubric version, settings digest and caller key before submission. A retry with the same request reuses a validated reply. Changed evidence, an in-flight attempt, lost response or exhausted ledger returns `unavailable` without resubmission. The bounded offline ledger stores replies and reservations in memory. Share it across dispatchers and limit its lifetime to the review batch. The worker receives a stable delivery digest. Production billing across restarts requires durable reservation and deduplication by this digest before provider submission.

## Offline evidence

The [recorded run](../tests/engine/test_judge_dispatch.py) selects a Codex executor with a pinned writable checkout and a Claude judge with a pinned review skill, read-only CI log MCP and a quote-checking helper. The [worker audit](../tests/engine/test_team_evaluator.py) runs checkout controls in a separate process, including false repairs, missing trials and checker failure. [Preflight tests](../tests/engine/test_agent_node_config.py) cover denied options and resources, budget exhaustion and future registered harnesses. These tests use no live provider or real Claude CLI. Production worker isolation, external model behavior and durable billing remain unqualified.
