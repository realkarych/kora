# Graph execution

Each run uses one graph version. The scheduler selects ready nodes, a worker claims an attempt and the engine saves the verified result before advancing dependent nodes. Completed results survive service restarts.

## Scheduling

The [scheduler](../src/kora/scheduler/) repeatedly finds bounded sets of eligible work. The [engine](../src/kora/engine/) commits changes under the owning transaction. Concurrent schedulers must agree on one winning owner. A request waiting for capacity stays distinguishable from a failed launch.

After a run finishes, the next scheduling pass clears its mark under the run lock once all nodes and attempts have settled and no recovery, open wait or target hold remains. Later work can mark the run again.

ADR-0020 separates accepted backlog, logical run state and physical work. Count physical attempts until their execution actually ends. Waiting without an active workload consumes no worker slot. Track any outstanding acceptance and target hold separately. Count a run only once against its graph's running-run limit even when several branches execute concurrently. Apply the graph limit across versions. Refuse excess backlog. Keep capacity charged during uncertain cancellation and cleanup. Do not hold a database transaction while waiting on an agent or a code host.

The [bounded scheduler](../src/kora/scheduler/loop.py) uses the same [admission checks](../src/kora/engine/attempt_capacity.py) for each run. Admission reserves room under the global, namespace, graph and runtime limits. A worker can have fewer slots than the number of reservations. Writers that need both capacity and worker registration locks acquire capacity first. Each grant checks its [registered capacity](../src/kora/db/worker_claims.py) under the worker lock. If another slot finishes a candidate between discovery and [selection](../src/kora/engine/worker_claim_poll.py), skip it before loading claim inputs unless it still requires recovery. Preserve reconciliation of unresolved legacy grants. A replay returns the original grant while it is current. Recovery keeps unresolved attempts charged.

The [embedded dispatcher](../src/kora/standalone/worker_dispatch.py) registers one worker incarnation and serializes polls against its shared cursor. Each slot owns a task, private API, claim, sealed request descriptor, report input and result channel. It finishes one attempt before polling again. A rejected answer closes only its own attempt. A refusal at the private API stops further polls and lets other issued claims settle before reporting the error. A missing closure never counts as release.

The installed personal and team services still run one slot. The [offline exercise](verification.md#independent-runs) supplies a local response provider and uses up to four slots in one process. There is no public setting to increase installed capacity.

ADR-0021 splits an external observation into three steps. Capture the subject, inputs, current owner and observation token in a short transaction. Call the provider outside it. Apply the result in another short transaction only if the original subject and token are still current. Discard late results that no longer match.

### Weekly occurrences

Resolve the next matching [local weekday and time](../src/kora/engine/weekly.py) strictly after the reference instant. Skip nonexistent local times. Use the first instant of a repeated time once. Record the UTC instant and use the installed time zone rules when computing the following week. Resuming or changing a schedule cannot reopen its last consumed instant after a clock rollback.

The scheduler inspects one due binding per pass. Prepare its pinned version and fixed inputs outside the writer, using the same limits as a manual start. Under the start locks, compare the binding revision and due instant again. A start must still be within the half-open five-minute window at the final commit check. Missing that window records a deadline rejection. A long outage yields one rejection and advances directly to the next future week. A busy preparer can try again while the window remains open.

Commit the cursor, event and any [start receipt](data.md#schedule-records) in one transaction. A duplicate or stale reader cannot advance a paused, replaced or consumed binding. A full backlog records a rejection with quota usage. An overlap skip gets a durable receipt. Neither creates a run. There is no queue of missed starts. Run deadlines and worker capacity still apply independently after acceptance.

## Attempts

One attempt represents one runtime submission and one unit of usage accounting (ADR-0007). Record its inputs, owner, deadline, result and usage. The engine accepts updates only under the current grant for the assigned execution domain (ADR-0017).

The earliest applicable attempt, subgraph or run deadline governs execution (ADR-0022). The original deadline sets the nominal time to request interruption and, 30 seconds later, forced termination. Actual termination can occur later. Confirm resource release before returning capacity. Track provider rate and quota limits separately from agent failures (ADR-0024).

The [executor](../src/kora/executor/launcher.py) owns both ends of each pipe from creation until a child starts. A failure to create a later pipe or launch the child closes every descriptor already acquired for that step. After a successful launch the executor retains only the parent ends.

The personal and team workers preserve the [terminal Codex failure](../src/kora/plugins/harness/codex/terminal_result.py) in run history. The native Codex codes `rateLimitExceeded` and `usageLimitExceeded` yield `provider_limited`. The native code `unauthorized` yields `config_error`. Other failed turns and unexpected interruptions yield `harness_error`. This includes [generic connection and retry failures](../tests/plugins/harness/codex/test_terminal_result.py) even when Codex reports HTTP 401 or 429. A completed turn with an invalid answer yields `artifact_invalid`. Keep observed usage for failed turns and exclude provider messages from the history. Cancellation and worker shutdown retain their own handling.

### Docker worker closure contract

Control-plane `attempt_dispatcher` rows remain the sole execution authority; no database migration stores Docker container IDs. The [`DockerRuntime`](../src/kora/plugins/runtime/docker/runtime.py) adapter keeps a host-side fsync-backed [`BindingRegistry`](../src/kora/plugins/runtime/docker/registry.py) (atomic JSON plus `flock`) tying each grant to its execution domain, request digest, nonce, full 64-hex container ID, immutable `sha256:` image digest, and initial `StartedAt` before launch.

Docker termination uses the dedicated `EvidenceScope.CONTAINER_CGROUP_V2` (`container+cgroup_v2`) scope in [`evidence.py`](../src/kora/protocols/evidence.py) with structured `ContainerTerminationEvidence`: full 64-hex `container_id`, matching `domain`, `attempt`, `request_digest`, and `nonce` labels, immutable `sha256:` `image_digest`, `restart_count == 0`, unchanged `confirmed_started_at == started_at`, `status == "exited"`, `pid == 0`, host `cgroup_absent == true`, and an explicit `oom_killed` boolean. [Heartbeat evidence](../src/kora/engine/heartbeat_evidence.py), [agent completion](../src/kora/engine/agent_completion.py), and the [team worker](../src/kora/standalone/team_worker.py) accept `container+cgroup_v2` only for `runtime="docker"` (verifying `request_digest` at completion and worker delivery) and strictly refuse `leader_group` and other host-PID scopes for `runtime="docker"`, as well as `container+cgroup_v2` for non-Docker runtimes.

Remove a candidate container and its anonymous workspace volume only after termination inspection and host cgroup v2 absence evidence are captured and verified. Unconfirmed termination keeps attempt capacity charged.

The personal SQLite service runs one local attempt at a time. One or two Codex steps can supply an installed Python report command. It checks the graph at deployment, start and admission, binds the entire parameter object to the run and seals the literal prompt and JSON input before launch. The agent runs in an empty directory. This path has no checkout, Git output or approval. Configuration and parameters each have a 64 KiB limit. The model turn is limited to 90 seconds with time reserved for shutdown.

After the runtime stops, the worker can retry one refused submission across the usage report and closure heartbeat. Only a retryable `API002` with reason `lock_timeout` permits resending the rejected payload. The server rechecks the current grant. The worker never reruns the workload or resubmits accepted usage. A second refusal keeps capacity charged. This retry excludes no-runner receipts, conflicting evidence and responses of unknown outcome.

The embedded worker sends usage and closure through the private API. Completion verifies the live grant, request, answer schema, session and saved usage before committing both artifact references and the terminal state together. Failed or incomplete turns publish no answer. The server checks that a successful result records one completed Codex turn with a complete, empty denial log before storing an HTTP worker answer. The engine repeats that check at publication and when reading saved results.

Before storing a new Codex answer, the [artifact writer](../src/kora/standalone/agent_artifacts.py) requires the session to identify the Codex version pinned for the installation. An unknown or different version fails the attempt with `artifact_invalid`. Refusing an inconsistent answer preserves recorded usage. Storage can retain unreferenced content after an interrupted publication. Reads recheck the saved pair and its source binding. A later Codex upgrade leaves earlier sessions readable. Unknown prices remain unknown.

The report uses a separate claim. Admission binds the published summary version to the originating run. The service checks that binding again at claim and replay, then compares the parameters with the sealed Codex request. A failed agent leaves the dependent command upstream-failed. A missing or corrupt input prevents launch and closes the command attempt. The API validates the report and publishes it with its command receipt. For an agent followed by a report, `result` identifies the command attempt and returns the agent's usage and coverage.

### Sequential personal agents

In the [CI triage graph](graph.md#check-a-draft-against-the-original-evidence), only the first agent starts ready. Its successful completion publishes a checked summary and session together and marks the run for scheduling. Failure leaves the second agent `upstream_failed` without an attempt. Cancellation stops further dispatch. Each turn has a separate grant, ephemeral session, usage record when available and closure evidence. The existing single slot, deadlines, 90-second turn limit and personal tool restrictions apply to both.

[Admission and claim](../tests/engine/test_agent_chain.py) require the successful producer's published summary and matching session. The second attempt binds the summary version as `draft` and the node records the consumed version. Claim, replay and recovery recheck the current producer, artifact type, contract and checksums against the pinned release and saved validation. A restart between turns can resume from the published pair even when a newer release has become the default. It cannot replace an unresolved grant with a fresh execution.

The private API verifies the first sealed request, parameters, artifact contents and usage before dispatch. The second literal JSON request binds the producer path, attempt ID, version and summary digest. Its task stays literal. Kora appends the original data and the draft as one bounded JSON object marked as untrusted. It never evaluates templates in either value. The model can still be misled by the input. If the required content is missing, inconsistent or too large after claim, the worker records that no process started and closes the failed attempt.

Delivery rechecks the source and the sealed request. Publication checks the input binding under the run lock and writes a `consumed` lineage edge from each terminal artifact to the original summary. Only the terminal agent's verified summary is a run result. [Saved reads](../src/kora/standalone/agent_records.py) check both artifact pairs, sealed inputs and lineage, return usage in execution order and combine coverage using the weaker completeness and gaps from either turn. A missing or inconsistent source prevents a result.

## Branch readiness

The [readiness view](../src/kora/engine/readiness.py) orders instances by their data and control dependencies. During completion of the personal agent, the engine checks the saved expression facts against the pinned version and cuts the referenced fields from the verified summary and claim parameters. The [branch evaluator](../src/kora/engine/branch_selection.py) uses the existing typed CEL evaluator and its data and cost limits. The branch has no worker attempt.

Under the run lock, the engine records the consumed summary version, `branch_selection`, the `branch.selected` event and success in the same transaction. The excluded target becomes `skipped`. A failed producer leaves the branch and both targets `upstream_failed`. An evaluation error fails the branch with `config_error` and leaves both targets `upstream_failed`. Admission, claim, replay and saved result reads check the current selection and summary version. Only the selected report consumes a command attempt. The result carries the original agent usage.

A branch owns only the direct targets named in its cases or alternative. Selection remains mandatory for those targets even with a permissive trigger rule. An ordinary control dependency on the branch counts toward the dependent node's own rule. A skipped target does not automatically skip a later join.

### Two paths in one run

The [engine scenario](../tests/engine/test_join_readiness.py) uses one pinned version and one run on SQLite and PostgreSQL. Both sibling steps can satisfy their dependencies before either has an attempt. Each reservation counts against the node and runtime limits. Together they occupy one running run. A smaller worker can defer the second grant even when both reservations fit. The [independent runs exercise](verification.md#independent-runs) measures a separate run per target.

[Settlement](../src/kora/engine/dependency_settlement.py) and [admission](../src/kora/engine/attempt_admission.py) wait for all distinct data and control predecessors to finish, including for `one_success` and `one_failed`. The join then applies its own `trigger_rule` and requires every mandatory producer to have succeeded. A failed or skipped producer can supply an absent optional input. A missing publication from a successful producer blocks admission. Bind published versions by input name and recheck them under the run lock before reserving an attempt. Competing admissions can queue the join only once.

The scenario uses the engine below the deployment checks, local worker evidence and fixture publications. It exercises both completion orders, reopening the database, cancellation, rollback and grant replay. The general form with arbitrary producers, trigger rules and optional inputs remains unavailable in both installations.

### Personal comparison

The [ticket comparison](graph.md#compare-two-independent-answers) admits exactly two independent local Codex agents and one terminal report. Both roots can be ready at once. The installed service executes them one at a time. Only the offline comparison test uses two worker slots with local replies. The team profile rejects the comparison.

Each node gets one attempt and at most 90 seconds of work within the existing lease and deadlines. The run parameters and each agent configuration are separately limited to 64 KiB. Agents have no tools or checkout. The trusted command receives at most 1 MiB on standard input and writes at most 256 KiB to `report.json`. Each slot uses its own grant, sealed request and result channel. The scheduler accounts for each attempt and keeps the run open until both agents settle. If either fails, the command becomes `upstream_failed` without an attempt.

Admission, claim and replay bind both mandatory publications by name. The [command request](../src/kora/engine/report_inputs.py) uses `kora.feedback.join.v1` for this shape. It binds the run, graph version, parameters, command attempt and script revision to a producer path, attempt, summary version and digest for each of `left` and `right`. Single-source requests retain their original format. Before launch the service checks both summary and session pairs, usage and sealed agent requests against the pinned run. An unavailable input closes the command attempt without starting a process. Publication rechecks the bindings under the run lock. Saved reads recheck the evidence, receipt and computed report.

### Subgraph execution

The [ordinary scheduler](../src/kora/scheduler/subgraphs.py) can opt into [subgraph execution](../src/kora/engine/subgraphs.py) for a promoted run. Its running sweep handles top-level wrappers, agents and commands. The installed and team profiles keep their existing admission rules. This internal path supports a local body of agents, commands and binary branches. Nested wrappers, wrapper overrides, body imports and exports, and body limits other than a timeout are outside this path.

Under the run lock, acquire global, namespace, graph, runtime and applicable target locks in order. Check the pinned version and run deadline before advancing. Once dependencies permit, start the wrapper's clock and insert the first body in the same transaction. The wrapper stays running across iterations. A restart reads its saved number and the corresponding children. A missing child or a conflicting expansion blocks advancement.

A branch uses one settled local structured output and the run parameters. Read the payload outside the writer. Recheck the wrapper, source version, producing attempt, output contract, payload size and digest under the lock. Use the saved typed CEL sites for the boolean condition and any string failure reason. An ordinary route can finish the body. A selected `$fail_attempt` ends the iteration. The [versioned body policy](data.md#subgraph-iterations) permits another iteration only for a selected retryable failure within its limit. A failed condition evaluation is a configuration failure. Exhaustion fails the wrapper. A successful body succeeds the wrapper and makes downstream dependencies eligible.

The [dependency reader](../src/kora/db/dependency_reads.py) resolves a selected local name within the current iteration. If `loop@2.decide` selects `right`, only `loop@2.right` can take that route. Recheck the branch's consumed version against its producer. [IR010](../src/kora/ir/graph_links.py) forbids invariant branches and invariant direct targets. Only a successful invariant producer can supply its earlier output to a later iteration.

Run cancellation stops new work. The earliest run, wrapper or attempt deadline wins, with outer scopes first on a tie. Reaching the wrapper deadline fails it and cancels unfinished children. An undispatched attempt can release its reservation once the engine proves it never had a grant. A dispatched attempt keeps capacity until closure is verified. A retry waits for physical cleanup. The [startup lease sweep](../src/kora/scheduler/tick.py) marks uncertain execution for recovery. Replaying an active receipt returns its original grant. After a lease expires, the same domain can obtain a recovery grant for that attempt. Multiple dispatchers or incomplete shutdown evidence keep recovery outstanding.

## Operator cancellation

Renewing a worker lease alone leaves the cancellation preview valid, including its remaining pages. The revision tracks the attempt's owner and lease epoch, grant history and its verification, claim source revision, execution and recovery state. A new grant or sealing a request invalidates the preview even when the list of affected attempts stays the same.

The [run cancellation transaction](../src/kora/engine/run_cancellation.py) takes the run lock, checks live namespace grants and compares the [preview revision](interfaces.md#cancel-a-run). It acquires capacity locks before changing state. The request event and logical cancellation commit together. The earliest run, active wrapper or attempt deadline takes precedence through commit. A preview that crosses an unprocessed deadline is stale. Once the scheduler records the timeout, a fresh cancellation preserves the prior timeout cause. The scheduler still owns target release.

A grant, an execution handle or an uncertain runtime keeps the reservation charged. For an installed top-level attempt, Kora checks closure evidence whether the worker’s final heartbeat arrived just before cancellation or arrives afterwards. The engine checks the original live lease, single dispatcher, verified grant history, request binding and runtime evidence before closing the attempt. It preserves usage and closure evidence without publishing late output or inventing a worker result. Incomplete evidence or multiple dispatchers leave the attempt in recovery. A no-runner receipt requires both an absent execution handle and an absent prior observation, including when the request was already sealed.

A worker rechecks the exact grant after a refused seal and before dispatch. When cancellation precedes launch, it records a no-runner receipt and dispatcher closure if its local registry supports them. If the team harness has already started, a cancelled dispatch requires the supervisor to confirm process shutdown, sweep the execution domain and record runtime and dispatcher closure before polling again. Without that proof, the reservation stays charged. The embedded worker retires only the matching private claim, descriptor and report channel. When cancellation commits between closure and completion, the worker endpoint returns a non-retryable `API002` with reason `grant_cancelled` only for the same worker, dispatcher, incarnation, domain, lease epoch and sealed request digest. The worker discards the late result and continues polling. Other conflicts remain failures.

## Implementation anchors

- [Run promotion](../src/kora/engine/run_promotion.py), [attempt claims](../src/kora/engine/attempt_claims.py), [lease recovery](../src/kora/engine/lease_recovery.py), [completion](../src/kora/engine/completion.py) and [retry policies](../src/kora/engine/graph_retry_policies.py).
- [Local supervisor](../src/kora/plugins/runtime/local/supervisor.py), [registry](../src/kora/runner/registry.py) and [GitHub integration](../src/kora/plugins/vcs/git/github.py).
- [Claim test](../tests/engine/test_first_grant_and_replay_are_complete_and_replay_is_read_only.py) and [publication refusal tests](../tests/plugins/vcs/test_github_change_request_refusals.py).
