# Capabilities, regression evals and authoring

This document defines the target design for three layers that turn Kora from a basic workflow runner into a release-gated system for team-owned coding-agent graphs:

1. **Capabilities:** versioned skills and MCP server contracts with lightweight attribution and drift detection.
2. **Native regression evals:** running captured failure cases and harness/skill matrices on Kora's own execution engine before changing the default release.
3. **Authoring DX:** ergonomics for readable graphs and multi-repository workflows without executing graph-author Python on the control plane.

```mermaid
flowchart LR
    A[Versioned graph in Git] --> B[Candidate worker]
    B --> C[Deterministic check]
    C --> D[Bound approval]
    D --> E[Publish]
    C -. Failed run .-> F[Capture draft case]
    D -. Rejected output .-> F
    F --> G[Eval suite in Git]
    G --> H[EvalRun candidate-only]
    H --> I["Diff report and release gate"]
    I --> A
```

**Current status:** [Compare saved runs](#compare-saved-runs) is available today. [ir.schema.json](../knowledge/specs/ir.schema.json) already reserves `skills`, `mcp_servers`, `harness`, `model`, `tool_policy`, `sandbox`, and `network_policy` on `AgentConfig`, and [scenario.schema.json](../knowledge/specs/scenario.schema.json) covers offline deterministic wiring tests with fake outcomes. [Personal coding](graph.md#work-on-a-trusted-project) supports skills from the registered commit and optional native user MCP servers. Independent skill packages, server drift checks, native `EvalRun` execution and the team capabilities below remain planned.

## Planned Git flaky-test workflow

The [bounded checkout example](../examples/flaky-test/VERIFIER.md) already carries one verified local change into Inbox. The [learning exercise](../examples/flaky-test/learning/README.md) reviews a separate change to the graph after a person confirms the regression case. It checks the original failure, accepted wait, missed update and stale banner. These are deterministic controls on a single example. Neither a new skill nor a new default graph version is installed automatically.

The planned Git workflow described in [`ir.schema.json`](../knowledge/specs/ir.schema.json) and the [authoring roadmap](#3-authoring-dx-and-fleet-ergonomics) extends this same static graph model to code changes. A CI webhook starts a coding agent with pinned local skills and a read-only CI MCP server (ignoring repository configs by default) while holding zero push or merge access. An independent check command with protected verifier and config paths stress-runs the test and rejects added sleeps, retries, or skips. Human approval binds to the exact candidate diff and check digests before a separate privileged publisher opens the PR, and saved failures keep their inputs, traces, artifacts, and recorded cost to feed the next graph version.

## 1. Skills and MCP capabilities

Teams already maintain shared agent skills (instructions and helper scripts) and MCP servers. Without explicit contracts in the graph release, upstream changes silently alter quality and spend.

### Pinning what Kora controls

- **Planned skill packages.** `AgentConfig.skills` in [ir.schema.json](../knowledge/specs/ir.schema.json) currently accepts `array[string]` with `additionalProperties: false`, so digest pinning requires an IR schema extension (paralleling `CommandConfig.resources`). The proposed compiler resolves regular local skill files (rejecting symlinks and enforcing file-count and total-byte bounds), records SHA-256 content digests in the compiled IR, and stages content-addressed skill bundles for deployment so the control plane never reads client paths ([interfaces](interfaces.md#one-operation-several-clients)). Workers verify the pinned digest and mount skill bundles read-only before starting the agent session.
- **MCP server declarations:** Build on the existing `McpServer` fields in [ir.schema.json](../knowledge/specs/ir.schema.json) (`secret_env`, `network_policy`, `headers`, `digest`) and extend the IR contract where per-server tool allowlists or candidate read-only policies are required. For remote HTTP MCP servers, a candidate `read_only` boundary must **never** trust server-reported `readOnlyHint` annotations; enforce it through read-only credentials/scopes, explicit tool allowlists, and fail-closed `McpServer.digest` / `tools/list` pinning. Reject unsupported restrictions fail-closed, matching [trust rules](trust.md).
- **Harness and model configuration:** Retain explicit `harness` (including pinned version tags where supported) and `model` fields in the frozen release so retries and audits stay attributable.

### Detecting drift in what Kora cannot lock

Remote MCP servers and vendor-hosted models can change behind the same URL or model name.

- **Tool-manifest digest:** At session initialization, record the SHA-256 digest of the canonicalized MCP `tools/list` response for each attached server, and fail closed or record an explicit drift event on mid-session `notifications/tools/list_changed`. Surface manifest changes in run inspection and eval diffs.
- **Lightweight session attribution:** Because `AgentSession` revision 1 has `additionalProperties: false` on `metadata` ([AgentSession.schema.json](../knowledge/specs/artifacts/AgentSession.schema.json)), adding attribution counters requires a new `AgentSession` artifact revision (ADR-0018, [data and evidence](data.md#stored-records)). Store bounded-cardinality counters with validated identifiers only (invoked skill names, MCP server/tool call counts, and tool error counts — never tool arguments or raw payloads). Keep summary pass/cost/manifest-digest data accessible to `Viewer` and detailed per-attempt trace/attribution slices gated by `Viewer` and `transcripts`.

## 2. Native regression evals and benchmarks

### Rehearse a CI diagnosis change offline

From a checkout with the [development environment](verification.md#local-checks), compare the [synthetic recordings](../examples/ci-decision/cases.json) before changing a prompt. The [exercise](../examples/ci-decision/compare.py) compiles the [graph](../examples/ci-decision/graph.py) locally. It shares the [rehearsal](graph.md#turn-a-miss-into-a-regression-case) checks and Kora's pair classifications. It starts no runs, calls no model and saves nothing.

```sh
uv run --offline --no-sync python -I -B examples/ci-decision/compare.py
```

Both versions score **1/3**. On the target, `unit-tests`, B correctly chooses `inspect_test`. On the `integration-tests` control, B invents “during tests” even though the runner disconnected before tests started. This regression cancels the gain. Both miss the upstream failure in `package`.

Choose a confirmed miss on A before looking at B. Freeze the inputs and expected actions with a reviewer. Keep at least one control that A got right. Write one proposed instruction, for example “Quote the shortest exact text that distinguishes a failed assertion from a runner fault or an upstream failure.” Apply it to each log. Supply only the resulting B answers, keyed by job, with the target named on the command line.

```sh
uv run --offline --no-sync python -I -B examples/ci-decision/compare.py --proposal unit-tests <<'JSON'
{
  "unit-tests": {"next_action": "inspect_test", "quote": "expected 12, got 10"},
  "integration-tests": {"next_action": "inspect_runner", "quote": "Runner lost connection"},
  "package": {"next_action": "get_upstream_log", "quote": "Upstream build failed"}
}
JSON
```

This gives B **3/3**. The action must match and the nonblank quote must occur literally in that job's log. A shorter quote can pass. [Saved-run comparison](#compare-saved-runs) instead requires the entire expected JSON value, including the quote. Object key order and whitespace between fields do not matter.

Try omitting `integration-tests` or setting its answer to `null`. Its pair becomes `incomplete` and stays in the denominator. The exercise requires a demonstrated fix on the target and a passing B on every control. Exit zero means the report completed, even when blocked. An independent person must still judge relevance. For instance, “Setup” occurs in the log but gives no evidence of a runner fault. Handwritten answers cannot demonstrate that a prompt improved a model.

Use 2–8 distinct synthetic jobs and up to 64 KiB of UTF-8 proposal JSON. Keep real logs, identities and secrets out. Unknown jobs, duplicate keys and malformed answers stop the comparison. The exercise withholds unmatched quotes from stdin.

To transfer this to checkout, [append a synthetic case](graph.md#turn-a-miss-into-a-regression-case) in a private copy. For `e2e-checkout`, use `FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending`. A might blame the runner based on `FAILED`. Expect `inspect_test` with the assertion as evidence. Select `--proposal e2e-checkout` and add that answer to the three controls above. This diagnosis alone cannot establish a race. Reproduce it separately, reject `time.sleep(2)`, and verify a bounded wait for the order update with the original assertion intact.

### Propose one CI prompt change for review

A new checkout failure is a product signal. A reviewer finding that the agent blamed the runner on the strength of `FAILED` is a reason to investigate the diagnosis rule. Before sharing anything, have a curator convert the mistake into a synthetic case and another person confirm the expected action and evidence. Keep links to the original incident inside its access and retention boundary. Never turn review comments directly into instructions.

The separate [improvement graph](../examples/ci-decision/improve.py) accepts only the first recorded job and log. Its manual entry point takes the exact `params` of `unit-tests`. A tool-free team Codex step suggests one hint and quotes the target. No controls, free-form feedback or repository access go to this step. The [Inbox](interfaces.md#review-a-team-result) asks a person to confirm the miss and whether the hint merits testing. Check the original log and the proposed instruction before answering. Reject unsupported suggestions and `abstain`. Approval completes only this run. The personal service cannot run this Inbox graph.

From the checkout root, compile locally and exercise the team worker and Inbox with a recorded suggestion. The SQLite test runs in an isolated service and checks both decisions. It makes no provider calls.

```sh
uv run --offline --no-sync kora compile examples/ci-decision/improve.py --format json
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_ci_decision_compare.py
```

#### Preview the exact change

Try this **handwritten** suggestion. For an actual review use the agent's `result.output` from Inbox and the reviewed `graph.py` source SHA-256. The [preview](../examples/ci-decision/candidate.py) accepts up to 64 KiB of JSON. It checks the example, compiled schemas and literal quote. Only two predefined lines can enter the prompt. The quote never becomes code or instructions.

```sh
uv run --offline --no-sync python -I -B examples/ci-decision/candidate.py \
  --preview 7d12bd0a9b83b8f633e0a70370dc8e55f1a0d64c77e5d4c8f8991ffd5cae2c7d <<'JSON'
{"hint":"quote_mismatch","quote":"expected 12, got 10"}
JSON
```

The preview adds “For inspect_test, quote both values if the log shows a mismatch.” The other choice, `prefer_assertion`, adds “Do not infer a runner fault from FAILED alone.” The script compiles a temporary copy and compares [Kora prompt profiles](../src/kora/api/graph_protection.py). Only the prompt and source digest may differ. Standard output is the patch. Standard error gives the new source digest. The checkout stays untouched.

#### Decide whether to keep it

The preview cannot authenticate an Inbox decision or measure a model. The recorded B answers above predate this patch. Never credit them to the candidate.

1. Freeze the baseline commit, reviewed examples, verifier and control set before requesting a suggestion. After human agreement to test, apply the reviewed patch to a separate evaluation copy. Compile it and match its source digest to the preview. Keep the verifier and references outside the candidate's control.
2. In a separately authorized test installation without production triggers, compare the two pinned versions on identical inputs. Run A then B, then B then A with fresh run IDs. Keep the same worker, model, environment and limits. Retain every attempt, cost and outcome. Publication can switch the default immediately.
3. For each round, verify the saved inputs and outputs. In a private copy of the synthetic suite replace only the A and B recordings with the observed answers and rerun `compare.py`. Check each row. The target needs `inspect_test` with the mismatch. The disconnect needs `inspect_runner` with evidence of the lost connection. Reject any invented timing. The package failure needs `get_upstream_log` with upstream evidence. A human who sees the answers without version labels must judge the quotes. Reserve additional unseen controls for real decisions and replace any exposed during debugging.
4. Stop on a regression, missing or cancelled run, damaged evidence, changed conditions or exceeded budget. Read both reports together. A must reproduce the target miss in at least one round. A round where A passed the target cannot demonstrate a fix by itself. B must pass every case in both rounds. An independent person outside the proposal, curation and comparison reviews the exact commit and evidence before any separate practice PR or release. A changed candidate or check needs another comparison. If quality falls, switch future starts back and inspect pinned schedules.

The example opens no PR and changes no release. Triggering comparisons, enforcing reviewer separation across steps and handing an approved commit to a publisher remain separate work.

### Compare saved runs

Use `kora eval compare` to check whether a graph change fixed a known problem or introduced a regression. Choose two distinct published version IDs of one graph in one namespace. For each case, select one saved run per version with identical input parameters. Supply a stable, non-sensitive case ID and the entire expected output object. Choose the answer independently of the two runs.

For example, the [Friday report](../examples/friday-report/README.md) counts distinct customers. Three delivery messages represent one customer, so billing ranks first. Find two existing runs on the [same five messages](../examples/friday-report/messages.json) with `kora runs --namespace default --graph weekly_report --json`. The manual and scheduled runs in the walkthrough use the same version. You need another version for this comparison.

Replace all four sample IDs below with your saved IDs. The CLI reads JSON from standard input. Omit `--json` for a readable summary.

```sh
kora eval compare weekly_report --namespace default --json <<'JSON'
{
  "baseline_version_id": "gv_01K00000000000000000000001",
  "candidate_version_id": "gv_01K00000000000000000000002",
  "cases": [{
    "id": "friday-distinct-customers",
    "baseline_run_id": "run_01K00000000000000000000003",
    "candidate_run_id": "run_01K00000000000000000000004",
    "expected": {"topics": [
      {"topic": "billing", "customers": 2, "message_ids": ["M2", "M5"]},
      {"topic": "delivery", "customers": 1, "message_ids": ["M1", "M3", "M4"]}
    ]}
  }]
}
JSON
```

If both reports match the [expected report](../examples/friday-report/expected.json), the case is `still_passing`. If the candidate counts three delivery customers, a previously passing case is `regressed`. Check the changes even when the overall counts agree.

| Case | Baseline | Candidate | Change |
| --- | --- | --- | --- |
| Friday distinct customers | pass | fail | regressed |
| Refund classification | fail | pass | fixed |

Here each version passes one of two cases. A valid classification can still be wrong. The [offline test](../tests/api/test_eval_saved_results.py) checks a delivery message classified as billing and checks the result again after damaging the saved artifact.

A verified match is `pass` and a verified difference is `fail`. Two differences yield `still_failing`. A run that is `pending`, `running`, `failed` or `cancelled` keeps that status. A successful run with no result is `missing`. Unreadable or corrupt evidence is `unavailable`. Either side without a verified answer makes the pair `incomplete`. Both outcomes remain visible. Keep every case in the denominator and investigate any incomplete pair before drawing a conclusion.

The [read-only operation](interfaces.md#compare-saved-outputs) checks full saved parameters and verified final results. It makes no model calls, creates no runs, and stores no suite or report. It never changes the default release. The comparison covers the submitted examples only. It cannot establish that two runs used identical external data or model behavior.

Suppose `report.json` contains one valid comparison with just the Friday case. Both versions classify the invoice (`M5`) as delivery, so the case is `still_failing`.

- **Are all pairs complete and free of regressions?** Yes. The [weekly report filter](../examples/weekly-report/README.md#gate-a-release-on-saved-runs) exits 0.
- **Did the candidate pass every submitted case?** No. The filter below exits 1. It also requires a nonempty comparison with complete pairs.

```sh
jq -e '.counts | .total > 0 and .incomplete == 0 and .candidate_passed == .total' report.json
```

Check the request separately against independently chosen case IDs and expected answers. Neither filter detects omitted cases or incorrect expectations.

### Paired staging evaluations

[Run the support-topic example](../examples/support-topic/evals/README.md) with synthetic messages and recorded responses. The existing saved-run comparison above stays read-only. The [team operation](interfaces.md#evaluate-a-recorded-team-candidate) creates new ordinary runs for the current protected release A and a staged prompt B. Both must have the same checked `message` input and single `classify.summary` structured output contract. Only the prompt may differ.

Use the published name of the protected graph in each request. For example, a team can protect `return_routing` and run `kora eval reports return_routing`. The installation resolves the name under lock from the configured namespace and graph IDs. The server checks the current selection against those IDs and verifies the name in the plan, the candidate and both graph versions. Only the protected graph can use this installation’s recorded worker for paired evaluations.

Both single-step checkers require a local Codex `classify` step, a required nonempty `message` string as its only parameter and a closed result object containing only the required string `topic`. Both compare the complete answer on every repeat. The graph name never selects a checker.

- `support_topic.exact.v1` keeps the original graph without a review declaration and the fixed enum `billing`, `delivery`, `other`.
- `review.exact.v1` reads the [review rule](graph.md#declare-outcomes-and-critical-errors) on `classify.topic` from A. Both versions must declare the same rule and their output enums must match the full ordered list of outcomes. A changed rule requires a new protected baseline. A prompt candidate cannot add, remove or reorder choices or change the critical errors.

For a return classifier, propose rules such as `{"check":"review.exact.v1","repeats":1,"seconds":300,"require_price":false}` and expected answers such as `{"topic":"accept"}`. The server copies `outcomes` and any `critical` pairs into the plan from the graph. The proposal supplies neither field. The server verifies the expected labels and available recordings against the vocabulary before committing the trial. It checks each observed answer against the same vocabulary when reading evidence. An out-of-contract answer cannot count as a valid comparison.

Propose one to four distinct case IDs with a message of at most 512 characters, the complete expected topic object and a short labeling rule. The installation owner pins the suite and rules by SHA-256 of validated UTF-8 JSON with sorted keys, two-space indentation, unescaped Unicode and a final newline. Preserve array order. The checker digest binds its name, output path, comparison and repeat semantics. The plan digest includes the derived choices and critical errors when present. Existing plans omit these fields and retain their original digests. The immutable plan also binds both versions, prompts, source files, IR, execution contracts, deployments, graph account revision, namespace policy, confirmed worker profile, submitters, protection revision and expiry. File digests establish content identity only. They do not attest a Git review.

For [checked review](../examples/checked-review/README.md), create a fresh compatible pair and pin `support_topic.quote.v1`. This checker and the version 3 Inbox proof retain the three fixed support topics and the original checker digest. The worker profile includes the recorded quotes and topics for each rendered request. Replacing a response changes the profile. The API independently compares `classify.summary.topic` with the label and checks the literal quote against that slot's original input. Two different exact quotes can pass. A wrong label and an absent quote are separate failures, even when they occur together. The report retains the verified intermediate answer on either branch. A missing input, corrupt artifact or unverified binding leaves the pair incomplete. The original full-object checker still requires its topic-only schema.

A separate person confirms the unserved plan before an Operator can start. The scheduler alternates A then B and B then A across adjacent pairs. One or two rounds give at most 16 new runs. The same validated input goes to both sides. Each fresh turn receives only its own input. The expected topic, case rule, other cases and responses stay outside the turn. The recorded profile serves a bounded local response map and has no model or tool transport. A missing recording produces a technical failure.

Before the first plan at a selection revision, the listing checks the saved graph and execution contract against the protected deployment and prompt. This check can run while a deployment is in progress. The listing sets `can_propose` to false if the profile is incompatible or the saved graph and contract together exceed 256 KiB. A proposal still requires full preparation and validation of both versions. Reading a report still requires transcript access and its own evidence checks.

If a confirmed plan has no `start` hint in `kora eval reports GRAPH`, check your Operator grant, worker availability and whether another evaluation is running. Ask the graph owner to check the graph account and the confirmed plan if the hint stays absent. Disabling and re-enabling the account changes its revision. An older confirmation cannot start under the replacement account. Ask an Editor for a new plan and obtain independent confirmation. A candidate can have only one plan per selection revision, so use a fresh candidate if that revision is unchanged. The listing omits run details and still works for a Viewer without transcript access.

The report shows each side of each round, including the first answer, repeat stability, complete-pair and all-planned denominators, fixes, regressions, missing evidence and attempt costs. Price and token completeness are independent of correctness. Set `require_price` to block eligibility without complete pricing. The checked-in rules accept partial recorded usage with explicit execution limits.

The latest result of an active evaluation is provisional until the worker closes and the scheduler saves its evidence fingerprint. It cannot authorize a release. A cancelled turn can report usage after the run ends. Its settled cost includes that usage and uses the latest of the run finish, usage and coverage timestamps. Future observations block release.

When Kora cannot verify a run’s usage, its cost stays null and the aggregate for that side records a missing report. Coverage is unavailable, with no total USD estimate or observation time. Readable attempts still contribute their model counts and any known USD subtotal. An unstarted slot contributes no usage. Missing output evidence alone does not erase verified usage.

A finished, unexpired report is eligible only if every pair has two verified responses, B passes the pinned checker on every repeat, no stop occurred and all checks remain current. A shared mistake blocks release. Re-read the original inputs, sealed requests, attempt IDs, session and summary artifacts and cost evidence when deciding. Missing or altered evidence blocks release even if a previous read passed. Eligibility remains separate from selection. The only decisions are manual, apply to recorded staging only and never allocate traffic.

#### Investigate an incomplete pair

With Viewer and transcript access, run `kora eval reports GRAPH --plan ev_ID` to find the run and attempt IDs for A and B. Use the same namespace for the following checks.

- For `failed`, inspect `kora events run_ID --json`. If you see `harness_error`, ask the worker owner to check that the pinned recorded profile contains a reply for the exact rendered prompt and input. The error alone does not establish that a recording is missing.
- For `unavailable`, `missing` or `changed`, check `kora result run_ID` and `kora artifacts run_ID`. A successful execution or listed summary cannot prove that the original bytes are readable. Ask the storage owner to verify retention, availability and integrity of the original summary and session. If the row has no verified cost, check `kora cost run_ID` and ask the owner to compare usage timestamps with the service clock.
- Reopen the report after recovery. Keep release blocked until the original evidence verifies or a new confirmed evaluation passes.

### Optional synthetic experiment

A passing `support_topic.exact.v1` pair or a passing `review.exact.v1` pair with declared critical errors can authorize [one synthetic series](experiments.md). A custom comparison without critical errors and a checked quote comparison retain the manual release and rollback flow without experiment controls or ticket allocation. Once authorized, its frozen role and verified final report govern release of that candidate. A descriptive decision requires explicit acceptance of uncertainty when the result is inconclusive. A safety or integrity failure blocks either path.

### Planned execution

General suite capture, arbitrary graph matrices, live providers and the scheduling designs below remain planned.

### Relationship to offline scenarios

- **Offline scenarios** ([scenario.schema.json](../knowledge/specs/scenario.schema.json)) supply fake agent outcomes and command overrides to verify graph topology, CEL branching, retries, and approval wiring quickly without model traffic.
- **Regression evals** run real coding agents and real deterministic checks against pinned inputs to measure pass rate, regressions, and cost per accepted change.

### Eval suite format in Git

Store eval suites next to `graph.py` (for example under `evals/*.yaml`) and review them in Git alongside graph changes. Per [interfaces](interfaces.md#one-operation-several-clients), the control plane receives eval suites as bounded serialized payloads (never reading local paths on the server) and records the canonical suite digest on `EvalRun`:

- `id`: stable case identifier used for baseline-to-candidate comparison.
- `params`: typed run parameters validated against the graph's parameter schema.
- `target` (optional): pinned `repo` and immutable `rev` (or a read-only fixture/snapshot reference) required for reproducible code tasks.
- `budget_limit`: per-case soft spend threshold and hard attempt/event bounds.
- `expect`: deterministic assertions over terminal node statuses, `CommandResult` exit codes, CEL predicates on `StructuredOutput`, and optional bounded trajectory invariants (for example, budget compliance or required/forbidden tool calls).

Eval cases stored in Git must never contain secrets or unreviewed sensitive inputs.

### Capturing failures without leaking secrets

Provide `kora eval capture <run_id>` with matching HTTP API and MCP `kora_eval_capture` operations, gated by `Viewer` and `transcripts`:

- The HTTP API returns a bounded draft payload with `Cache-Control: no-store` and never writes to server-side paths.
- Local CLI and authoring stdio MCP write that draft (non-secret inputs, pinned revision, and observed failure mode) to the operator's workspace.
- Because even non-secret `params` can contain sensitive or PII customer data ([graph definitions](graph.md#author-compile-release)), the author reviews, sanitizes, and commits the case to Git explicitly; Kora never commits raw run payloads automatically.

### Candidate-only execution, roles and matrix runs

Introduce `EvalRun` as a bounded batch wrapper over ordinary Kora runs (`kora eval run` / `POST /api/v1/namespaces/{ns}/graphs/{graph}/evals` / MCP):

- **Candidate-only cutoff:** Eval runs execute through candidate and verification steps and stop cleanly before any `human_input`, approval, or post-approval publication step (rather than blocking until expiry). Eval admission rejects graphs with unisolated side-effecting commands or writable MCP tools outside a read-only/sandboxed boundary, and runs under a non-publishing credential scope so external publication is impossible.
- **Roles:** `Operator` may start an `EvalRun` against already deployed graph versions. Defining or running matrix variant overrides requires `Editor`. `Viewer` reads aggregate diff reports; reading per-run inputs or detailed session attribution requires `Viewer` and `transcripts`.
- **Soft spend threshold + hard execution bounds:** Matching [data and evidence](data.md#cost-of-one-useful-result), `max_budget` is a **soft spend-gating threshold** evaluated against `known_usd_estimate` with headroom and an explicit policy for unpriced or subscription billing classes (`usd_estimate = null`). Pair it with **hard enforceable bounds**: `max_runs` (`cases * repeats`), per-attempt timeout, `max_events`, and namespace/global concurrency limits.
- **Repeatability:** Support `repeats=N` per case to report pass consistency (`pass@1` and `pass^k`) rather than single-run luck.
- **Matrix overrides:** Support comparing `vNext` vs `vCurrent`, or varying `harness`, `model`, or `skills` across cells without duplicating the graph file. Overridden `skills` must be digest-pinned and validated identically to compiled releases (never arbitrary unpinned paths or strings). Matrix overrides must **never widen** `tool_policy`, `network_policy`, `sandbox`, `protected_paths`, or `secret_env` beyond the base release and graph service account, and each cell must durably record its effective pinned definition digest.

### Diff report and drift schedules

Expose a structured comparison between a candidate `EvalRun` and a selected baseline across CLI, HTTP API, MCP, and the web console:

- **Outcome diff:** overall pass rate, explicit list of regressions (previously passing cases that failed), and newly fixed cases.
- **Economics:** cost per accepted change (including failed attempts and retries), token breakdown, and p50/p95 latency.
- **Drift and attribution:** changed MCP tool-manifest digests and per-skill/per-tool invocation deltas.

Extend Kora's existing scheduler (`trigger_binding`) so teams can run a small golden eval suite on a schedule and catch silent upstream model or MCP drift before users report it.

## 3. Authoring DX and fleet ergonomics

Keep the control-plane boundary unchanged: Python graphs still compile locally into static IR and CEL, and the control plane never executes graph-author Python. Improve authoring and multi-repo workflows across four targeted changes:

1. **Implicit data dependencies (`src/kora/graph/`):** When a node consumes an upstream output (for example `workspace=patch.change` or an explicit input reference), infer the dependency edge automatically and remove the need to declare `verify.after(patch)` in Git approval graphs.
2. **Direct approval bindings and explicit publish step (DSL + IR + runtime):** Replace the explicit `Input` list and separate `ApprovalBindings(vcs_ref=ApprovalTarget.CHANGE, gate_digests=["inputs.gate"])` in Git approval graphs with direct node/output references (`binds=[patch.change, verify]`), disambiguating `VcsRef` vs `CommandResult` by artifact type and rejecting ambiguous multiple `VcsRef` bindings. Adding an explicit post-approval publication step requires a matching IR and runtime/trust-boundary addition (separate publisher container and credentials per [architecture](architecture.md#deployment-choices) and [trust](trust.md#who-can-act-on-a-result)), not just a DSL change.
3. **Pydantic-to-JSON-Schema lowering (shipped static AST subset):** [src/kora/graph/pydantic_schema.py](../src/kora/graph/pydantic_schema.py) lowers declared Pydantic `BaseModel` subclasses for `params` and `output_schema` via purely static AST parsing ([graph definitions](graph.md#author-compile-release)), preserving zero-execution safety for `kora_compile` stdio MCP on untrusted checkouts and deterministically emitting Kora's closed Draft 2020-12 JSON Schema profile. Any future support for runtime Pydantic features outside that static subset must use an explicit opt-in client-side execution mode with a documented trust boundary.
4. **Parameterized `repo` and `rev` targets (DSL + IR + policy):** Allow graphs to accept `repo` and `rev` from `PARAMS` so one versioned graph can operate across a fleet of repositories. Enforce strict repository URL normalization and namespace allowlists (rejecting `file://`, embedded credentials, and flag injection), and preserve check independence: an untrusted runtime `rev` (such as an external PR head) must never supply the revision used to trust `protected_paths` or verifier checks.

## 4. Explicit non-goals for this phase

- **Live-traffic shadow mode:** Deferred until isolated Docker candidate execution (enforcing read-only or sandboxed side effects) and spend/execution caps are verified in production.
- Generic prompt playgrounds and judge suites remain outside scope. The [optional CI quote judge](run-review.md#optional-ci-quote-judge) answers one advisory question after a saved run. Personal can opt in with `KORA_PERSONAL_JUDGE=1` at startup and `judge=true` for each requested assessment.
- **Automatic PII redaction into Git:** Failure capture produces a local draft for explicit review rather than relying on best-effort automated redaction.
