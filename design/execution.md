# Graph execution

Each run uses one graph version. The scheduler selects ready nodes, a worker claims an attempt and the engine saves the verified result before advancing dependent nodes. Completed results survive service restarts.

## Scheduling

The [scheduler](../src/kora/scheduler/) repeatedly finds bounded sets of eligible work. The [engine](../src/kora/engine/) commits changes under the owning transaction. Concurrent schedulers must agree on one winning owner. A request waiting for capacity stays distinguishable from a failed launch.

Before it creates nodes or emits `run.started`, the installed scheduler checks the [pinned graph against its execution profile](../tests/engine/test_pending_promotion.py). This check includes the harness and runtime, even for local Claude. An incompatible run stays pending. The scheduler rechecks compatibility before attempt admission, deadline enforcement and settlement. The lease sweep still marks uncertain execution for recovery regardless of the installed profile. Personal retries and subgraphs require a personal scheduler. Inbox reviews require a team scheduler, and a checked review requires the recorded local Codex profile.

After a run finishes, the next scheduling pass clears its mark under the run lock once all nodes and attempts have settled and no recovery, open wait or target hold remains. Later work can mark the run again.

ADR-0020 separates accepted backlog, logical run state and physical work. Count physical attempts until their execution actually ends. Waiting without an active workload consumes no worker slot. Track any outstanding acceptance and target hold separately. Count a run only once against its graph's running-run limit even when several branches execute concurrently. Apply the graph limit across versions. Refuse excess backlog. Keep capacity charged during uncertain cancellation and cleanup. Do not hold a database transaction while waiting on an agent or a code host.

The [bounded scheduler](../src/kora/scheduler/loop.py) uses the same [admission checks](../src/kora/engine/attempt_capacity.py) for each run. Admission reserves room under the global, namespace, graph and runtime limits. A worker can have fewer slots than the number of reservations. Writers that need both capacity and worker registration locks acquire capacity first. Each grant checks its [registered capacity](../src/kora/db/worker_claims.py) under the worker lock. If another slot finishes a candidate between discovery and [selection](../src/kora/engine/worker_claim_poll.py), skip it before loading claim inputs unless it still requires recovery. Preserve reconciliation of unresolved legacy grants. A replay returns the original grant while it is current. Recovery keeps unresolved attempts charged.

The [subgraph planner](../src/kora/engine/subgraphs.py) checks the saved execution contract and its output inventory once per snapshot. It builds the branch expressions from the same verified graph. Within one [scheduler pass](../src/kora/scheduler/tick.py), the admission page can reuse the verified top-level predecessor names from that plan for one run and its pinned graph version. For a pending node in that run, a [fresh snapshot](../src/kora/engine/admission_snapshot.py) can defer contract preparation if any predecessor is still unfinished. Every candidate that proceeds still requires full graph, publication, dependency and capacity checks.

The [embedded dispatcher](../src/kora/standalone/worker_dispatch.py) registers one worker incarnation and serializes polls against its shared cursor. Each slot owns a task, private API, claim, sealed request descriptor, report input and result channel. It finishes one attempt before polling again. A rejected answer closes only its own attempt. A refusal at the private API stops further polls and lets other issued claims settle before reporting the error. A missing closure never counts as release.

The installed personal and team services still run one slot. The [offline exercise](verification.md#independent-runs) supplies a local response provider and uses up to four slots in one process. There is no public setting to increase installed capacity.

ADR-0021 splits an external observation into three steps. Capture the subject, inputs, current owner and observation token in a short transaction. Call the provider outside it. Apply the result in another short transaction only if the original subject and token are still current. Discard late results that no longer match.

### Recorded staging pairs

The [scheduler callback](../src/kora/api/evaluation_runner.py) resumes the durable job and admits at most one outstanding slot. It yields to outstanding work in the namespace. Launch uses ordinary preparation, capacity, run account, retention and event writes with an internal slot key. A trial start requires a recorded Codex execution binding, exact material, the running job and its plan identity. The run and slot binding commit together. A receipt retry or an internal attempt cannot add another observation.

On a recorded Codex installation, [promotion](../src/kora/engine/pending_promotion.py) and [maintenance](../src/kora/engine/staging_maintenance.py) require a pinned graph compatible with local team Codex. They accept a standalone agent with a literal prompt and a typed parameter input, that agent with an Inbox review or the exact five-node checked graph. Admission also compares the stored nodes with the pinned graph. The 32-node limit applies only to personal graphs.

On [checked graphs](../src/kora/engine/checked_review.py), agent completion requires the current recorded Codex capability. Losing it rolls back publication and review creation. Completion verifies the pinned graph and saved sources and executes the built-in check, branch and terminal transition in the same transaction. It compares the unmodified text literally, with no normalization, whitespace folding or case conversion. The first match supplies a zero-based half-open span in Unicode code points. Absence gives an empty span and fails the run with `manual_source_verification`. Invalid evidence is a technical failure. Neither failure requests approval.

For a match on an ordinary run, open a one-hour Inbox wait. On either side of a recorded evaluation, verify the internal run key and slot, skip the review and retain the checked answer. A completed evaluation slot never creates a wait, approval or human response. Retry and restart use the durable node states, branch selection and slot identity.

A plan allows 10 to 600 seconds in total, one attempt per run, up to 32 events per run with headroom for closure, and a maximum of 30 seconds for a recorded turn. Recheck the pinned worker, account, rights, inputs and plan at admission and dispatch. The recorded worker verifies its exact supervisor instance and response-map profile. Revocation, timeouts and operator stop close admission. Use the ordinary run cancellation and closure protocols before freeing the slot. After a restart re-read the job and its last slot. An incompatible worker cannot claim the run.

### Weekly occurrences

Resolve the next [cron match](../src/kora/engine/cron_expr.py) strictly after the reference instant using the installed time zone rules. Search up to eight years to cover leap days across a skipped century leap year. Skip nonexistent local times. Use the first instant of a repeated time once. Store UTC instants. Resuming or changing a schedule uses the later of the current time and the last consumed scheduled time as the lower bound.

The scheduler inspects one due binding per pass. Prepare the pinned version and fixed inputs outside the writer using the manual start limits. Under the start locks, check the binding revision and due instant again and calculate the next occurrence strictly after the current time.

- With `skip`, the window closes at the earlier of the following occurrence and the due instant plus `misfire_grace_seconds` (default 300). A start must remain inside this window through the final commit check. At or after the cutoff, record one deadline rejection for the entire gap.
- With `fire_once`, coalesce all due occurrences through the current time into one start attempt regardless of age. Use the first outstanding instant for the occurrence key, last fired key and scheduled time. Apply the usual authorization, overlap and capacity rules. A busy preparer can retry before the cursor advances.

Commit the cursor, event and any [start receipt](data.md#schedule-records) in one transaction. A duplicate or stale reader cannot advance a paused, replaced or consumed binding. A full backlog records a rejection with quota usage. An overlap skip gets a durable receipt. Neither creates a run. There is no queue of missed starts. Run deadlines and worker capacity still apply independently after acceptance.

## Attempts

One attempt represents one runtime submission and one unit of usage accounting (ADR-0007). Record its inputs, owner, deadline, result and usage. The engine accepts updates only under the current grant for the assigned execution domain (ADR-0017).

The earliest applicable attempt, subgraph or run deadline governs execution (ADR-0022). The original deadline sets the nominal time to request interruption and, 30 seconds later, forced termination. Actual termination can occur later. Confirm resource release before returning capacity. Track provider rate and quota limits separately from agent failures (ADR-0024).

The [executor](../src/kora/executor/launcher.py) owns both ends of each pipe from creation until a child starts. A failure to create a later pipe or launch the child closes every descriptor already acquired for that step. After a successful launch the executor retains only the parent ends.

For a local runner with Claude or Pi configured in `runner.json`, [`kora doctor --state-root`](../src/kora/plugins/runtime/local/harness_probe.py) requires exactly one policy provider (`policy_selection_required`). It checks that each file credential reference uses a name allowed by a `local-runner` prefix (`secret_reference_not_allowed`). The check never opens the credential files. A passing check cannot establish that a key exists or works.

The personal and team workers preserve the [terminal Codex failure](../src/kora/plugins/harness/codex/terminal_result.py) in run history. The native Codex codes `rateLimitExceeded` and `usageLimitExceeded` yield `provider_limited`. The native code `unauthorized` yields `config_error`. Other failed turns and unexpected interruptions yield `harness_error`. This includes [generic connection and retry failures](../tests/plugins/harness/codex/test_terminal_result.py) even when Codex reports HTTP 401 or 429. A completed turn with an invalid answer yields `artifact_invalid`. Keep observed usage for failed turns and exclude provider messages from the history. Cancellation and worker shutdown retain their own handling. Pi reports a bounded stream of events. A malformed stream, unmatched tool result, excess turn or unconfirmed termination cannot produce an answer. The recorded Team Pi profile rejects tool activity. The local HTTPS worker supports tools. Preserve validated usage even if the final text fails JSON or schema validation.

For personal and local HTTPS [Pi and Claude Code turns](../src/kora/plugins/harness/personal_cli.py), the worker sends one prompt on a dedicated stdin connection. It completes any required authorization before sending the first byte. After sending the complete prompt it closes stdin so the CLI can read to EOF while stdout remains open for events.

Personal workers collect [optional evidence](attempt-trace.md) for Claude Code, Codex and Pi in scratch directories. Personal Git worktrees keep trace capture disabled. Local HTTPS workers support capture for all three harnesses in scratch directories and worktrees. Attached Docker sessions support all three harnesses. Each worker observes the active invocation before parsing the candidate or checking its schema. Both a failed candidate and a successful retry can retain independent evidence. Seal records the negotiated version on the request descriptor without changing the request bytes. The HTTP worker attaches evidence only after a matching seal response and only within the existing completion budget. Blind experiment runs never negotiate capture.

Upgrade the team server before the HTTP workers. Stop previous writers, [migrate the database](data.md#attempt-evidence) to `attempt_patches_0047` and deploy the new server on every endpoint serving worker traffic. Older workers can keep using the legacy seal request with the upgraded server. Upgrade workers only after all servers accept the [trace offer](attempt-trace.md#worker-handoff). An older server rejects that field at seal, before execution.

A trace contributes zero published artifact versions. A successful agent still publishes its result and `AgentSession` v1 together. A failed attempt publishes neither. Failure to capture, validate, stage or publish optional evidence leaves usage accounting, settlement and retries to the ordinary completion path.

### Docker worker closure contract

Control-plane `attempt_dispatcher` rows remain the sole execution authority; no database migration stores Docker container IDs. The [`DockerRuntime`](../src/kora/plugins/runtime/docker/runtime.py) adapter keeps a host-side fsync-backed [`BindingRegistry`](../src/kora/plugins/runtime/docker/registry.py) (atomic JSON plus `flock`) tying each grant to its execution domain, request digest, nonce, full 64-hex container ID, immutable `sha256:` image digest, and initial `StartedAt` before launch.

Docker termination uses the dedicated `EvidenceScope.CONTAINER_CGROUP_V2` (`container+cgroup_v2`) scope in [`evidence.py`](../src/kora/protocols/evidence.py) with structured `ContainerTerminationEvidence`: full 64-hex `container_id`, matching `domain`, `attempt`, `request_digest`, and `nonce` labels, immutable `sha256:` `image_digest`, `restart_count == 0`, unchanged `confirmed_started_at == started_at`, `status == "exited"`, `pid == 0`, host `cgroup_absent == true`, and an explicit `oom_killed` boolean. [Heartbeat evidence](../src/kora/engine/heartbeat_evidence.py), [agent completion](../src/kora/engine/agent_completion.py), and the [team worker](../src/kora/standalone/team_worker.py) accept `container+cgroup_v2` only for `runtime="docker"` (verifying `request_digest` at completion and worker delivery) and strictly refuse `leader_group` and other host-PID scopes for `runtime="docker"`, as well as `container+cgroup_v2` for non-Docker runtimes.

The [attached session](../src/kora/standalone/team_docker_session.py) uses a single non-TTY Engine connection. After native startup the worker checks the live lease, graph account and current registration over HTTPS. It checks the immutable container identity, isolation settings, volume and populated cgroup again before sending the prompt and schema. Stop and expiry prevent dispatch. For Claude Code, the worker writes one canonical JSON schema line followed by the native stream-JSON user message and EOF. The entrypoint consumes only the first line for `--json-schema` and leaves the message on stdin. The host checks the structured result against the sealed schema. Pi consumes the prompt through stdin followed by EOF. Codex receives a single turn over its app-server protocol. The worker drains stdout to EOF and rejects trailing messages. It compares the final status with the durable exit record. Only a successful native turn with a clean exit, no out-of-memory kill, no external tool activity and a matching harness can publish an answer.

The supervisor removes a started container and its named workspace volume after verifying termination and host cgroup absence. It persists the original grant and dispatcher acknowledgement separately. During execution, periodic heartbeats check cancellation independently of the prompt authorization. A verified interruption can report termination after the supervisor joins. Cancellation closes a proven single-grant attempt. A timeout or infrastructure failure has no answer.

[Recovery](../src/kora/standalone/team_docker_recovery.py) reads the authenticated grant history to its exact tip. It compares the first grant under a host lock, verifies the sealed request digest and checks the original container binding. For every previous dispatcher it requires a matching acknowledgement or proof of process exit on the same host, boot and PID namespace. Repeated recovery reports reuse the recorded evidence. Recovery sends a heartbeat only. An unproven start, incomplete shutdown or multiple dispatchers keep capacity charged under the [attempt rules](#attempts).

The personal SQLite service runs one local attempt at a time. One or two steps using the selected harness (Claude Code, Codex or Pi) can supply an installed Python report command. It checks the graph at deployment, start and admission, binds the entire parameter object to the run and seals the literal prompt and JSON input before launch. Every personal agent gets tools, shell and network access. Without a registered project the worker creates a private empty directory for the attempt and removes it after confirmed shutdown. Configuration and parameters each have a 64 KiB limit.

After the runtime stops, the worker can retry one refused submission across the usage report and closure heartbeat. Only a retryable `API002` with reason `lock_timeout` permits resending the rejected payload. The server rechecks the current grant. The worker never reruns the workload or resubmits accepted usage. A second refusal keeps capacity charged. This retry excludes no-runner receipts, conflicting evidence and responses of unknown outcome.

The embedded worker sends usage and closure through the private API. Completion verifies the live grant, request, answer schema, session and saved usage before committing both artifact references and the terminal state together. Failed or incomplete turns publish no answer. The server checks that a successful result records a complete, empty denial log and a completed session for the selected harness. Personal Pi sessions can contain 1–128 model turns. All other sessions require one turn. The server checks these facts before storing an HTTP worker answer. The engine repeats that check at publication and when reading saved results.

Before storing a new agent answer, the [artifact writer](../src/kora/standalone/agent_artifacts.py) requires the session to identify the graph's harness and the exact adapter version registered for the installation. For Personal this identifies the Kora adapter protocol. The native CLI may have a different version. The node can supply model, effort and temperature in the sealed request. The worker records the model reported by the harness, including a Codex reroute. An unknown or different version fails the attempt with `artifact_invalid`. Refusing an inconsistent answer preserves recorded usage. Storage can retain unreferenced content after an interrupted publication. Reads recheck the saved pair and its source binding. A later harness upgrade leaves earlier sessions readable. Unknown prices remain unknown.

The report uses a separate claim. Admission binds the published summary version to the originating run. The service checks that binding again at claim and replay, then compares the parameters with the sealed agent request. A failed agent leaves the dependent command upstream-failed. A missing or corrupt input prevents launch and closes the command attempt. The API validates the report and publishes it with its command receipt. For an agent followed by a report, `result` identifies the command attempt and returns the agent's usage and coverage.

### Personal coding attempts

The scheduler checks registered projects while promoting and maintaining personal runs. The [embedded worker](../src/kora/standalone/personal_worker.py) and its private API independently rebuild the request, including the sealed workspace revision. A lost grant fails the attempt without falling back to scratch. Each personal agent attempt can use up to 900 seconds, bounded by stall and run deadlines. The worker watches the current lease, renews it through heartbeats and requests stop 15 seconds before expiry if it cannot renew.

For a pinned workspace, [project preparation](../src/kora/standalone/personal_repositories.py) reads the selected blobs from the approved commit, checks size and media headers or UTF-8, then verifies actual checkout bytes and file types. Total image input is at most 1 MiB, each side at most 8,192 pixels and area at most 16,777,216 pixels. All selected skill files together fit in 256 KiB. Missing files and symlinks fail before provider use.

The [Git adapter](../src/kora/plugins/vcs/git/personal.py) creates `kora-<attempt>` under `$KORA_STATE_DIR/worktrees/<checkout-name>` for both Personal registration formats (or `$KORA_WORKTREES_DIR/<checkout-name>` when explicitly configured) and `~/src/worktrees/<checkout-name>` for Team, on branch `kora/<attempt>`. Use the attempt ID without its public `att_` prefix. Every node and retry starts at the registered commit, independent of earlier edits. Only declared structured outputs flow to subsequent nodes. Repeating a coding step can repeat external side effects.

After a successful native turn, the worker checks the worktree, repository and branch. A private alternate Git index captures tracked changes and non-ignored new files against the pinned revision. The worker writes the sibling `kora-<attempt>.patch` with mode 0600, never overwrites it and rejects patches larger than 8 MiB. No changes produce an empty file. A cancelled or failed turn may leave a partial worktree. The worktree, branch and patch remain local for manual review and cleanup. They are outside artifact retention. The service neither applies edits to the original checkout nor invokes a publisher.

For an authorized handoff, the [offline patch checker](../examples/local-coding/README.md#verify-a-private-patch-offline) works on a separate trusted clone per operator. Match the successful attempt, project and revision against the run and registration. Inspect on the worker and verify the unchanged file against the expected SHA-256 on the receiving side. Compare the resulting tree IDs. The temporary Git index and object store leave both clones unchanged. The digest establishes byte equality only. An empty patch carries no edit. Review the actual diff and repeat the project checks independently.

### Team Git patch handoff

The [local HTTPS worker](../src/kora/standalone/team_local_worker.py) retains the same private file and passes the exact bytes saved by the Git adapter to completion. The worker advertises support with `X-Kora-Patch: 1` at seal. For a visible local agent claim with a pinned repository, the server records and echoes `patch_mode` on the seal descriptor. The default `metadata` mode requests the attempt ID, base revision, size and SHA-256. Setting `KORA_TEAM_STORE_PATCHES=1` on the server requests `store`, which also requires the bytes in canonical Base64. The graph cannot select this mode. A missing offer or acknowledgement keeps the original wire format. Old workers cannot supply summaries retroactively.

On successful completion, the worker sends exactly the requested `patch` with the ordinary agent result. Only the Base64 characters of the negotiated payload extend the encoded request budget of 5 MiB plus 64 KiB. The maximum decoded patch is 8 MiB. The server checks the binding, size and digest where bytes are present before staging artifacts. Missing, unsolicited or inconsistent receipts cannot publish success. An error, a revoked grant or a failed result validation publishes no patch. The publication transaction rechecks the seal, attempt, run, authority and lease, then saves the [patch record](data.md#team-git-patches) with the successful attempt. Failed transactions leave no visible patch. Blind experiments, commands, scratch workspaces and Docker attempts never negotiate patches.

Drain attempts before changing the setting. Stop old writers, migrate to `attempt_patches_0047`, then update the server and local workers before relying on [downloads](interfaces.md#download-a-team-git-patch). Disabling storage leaves previously saved copies under the original run's retention policy. The server never reads a worker path or modifies a checkout.

### Offline checkout repair

The [flaky checkout exercise](../examples/flaky-test/README.md) separates a
single typed proposal from the decision to accept it. The trusted checker
reproduces the original assertion failure and a passing control before exposing
the synthetic input. It models one insertion on a virtual clock, runs the
unchanged assertion under each schedule and checks missing and stale updates.
The proposal cannot choose the schedule, replace the assertion or supply code.
The [example tests](../tests/cli/test_flaky_test_example.py) run the compiled
graph on a local personal service with recorded replies. The service saves
both schema-valid proposals. A separate process reads the saved output and
rejects the fixed delay even when it covers every scheduled update.

This offline result has no publication authority. To review a commit, start the separate [Team graph](../examples/flaky-test/review.py) with [local repair enabled](architecture.md#preparing-a-verified-local-change). A completed offline proposal cannot be promoted into a review.

### Prepare one local review commit

The [local candidate writer](../src/kora/plugins/vcs/git/local_candidate.py)
is an internal component for a trusted caller. An administrator supplies a
separate writable bare copy, its logical repository name, an exact base commit,
one literal file path and a trusted tool search path. Protect the copy, its
parents, configuration and Git tools from agents and reviewers. Use a
self-contained copy without linked worktrees or alternate object stores.
The [Inbox reader](architecture.md#opting-in-to-commit-reviews) uses only read operations. The server may write to the selected mirror only through the separate repair setting.

1. Call `read_original()` to get the original bytes, blob ID, SHA-256 digest
   and repository binding. Git reads the pinned commit even if the default
   branch has moved. The path consists of ASCII letters, digits, underscores,
   dots and hyphens in slash-separated components. Each component starts with
   a letter, digit or underscore and cannot end in a dot. Only mode `100644`
   is eligible. Each version is limited to 64 KiB of printable UTF-8 text
   with tabs and line endings allowed.
2. Run the administrator's check on the exact bytes. Stop on failure or
   cancellation. Only the trusted caller invokes
   `commit_verified(run_id, original, replacement)`. This interface accepts
   no commands or agent verdicts. The writer rereads the original, compares
   the binding and bytes, then builds a single-parent commit using a private
   Git directory and index. It checks the raw tree change, stored replacement
   and full-index diff before creating any branch. Diffs over 128 KiB fail.
   Git runs with bounded processes and isolated settings. No worktree,
   filters, hooks, signing credentials or network access are needed.
3. The only destination is `refs/heads/kora/review/<run-id>` using the run
   ULID without `run_`. Creation requires an absent ref. A fixed Git identity
   and timestamp make retries deterministic. The returned `VcsRef` identifies
   a `local_service`. Keep it with the exact diff and the three SHA-256
   digests for the original, replacement and diff. Use run history for timing.

After an interrupted write, repeat the same verified request. An existing
direct ref must match the recomputed commit exactly. A different head stops
the operation. The writer removes temporary files on exit and leaves any
unreachable objects to Git maintenance. Once a result is recorded, use the
[bound review head check](trust.md#approving-the-actual-result) to detect a
moved or deleted ref. The writer has no history of deleted refs. The
[Git tests](../tests/plugins/vcs/git/test_local_candidate.py) exercise this
boundary with real repositories. The writer cannot open an Inbox wait,
push a branch or contact a code host.

### From a proposal to a review

The [manual start](../src/kora/engine/start_acceptance.py) checks the operator, worker registration and graph account before asking the checker to reproduce the failure outside the transaction. It checks authority again at acceptance. Only the pinned version and [derived key](../src/kora/standalone/local_repair.py) can start. The same accepted inputs replay the receipt for as long as it is retained. Stop on a conflicting request. A schedule cannot start the configured repair version. Without a label record only the explicit manual start is available.

With [label admission](architecture.md#receiving-a-checkout-repair-request), the configured version accepts only the pinned webhook delivery. Before reproduction and again at acceptance the server checks the binding and its current Operator, worker registration and graph account. A replay rechecks authority and returns the existing receipt without rerunning the checker. The [admission tests](../tests/team_authorization/test_label_admission.py) cover concurrent delivery, a new default, revoked permissions and binding changes.

1. The tool-free agent returns one structured edit. A sealed request, verified grant history and Docker closure are required. The first completion transaction rolls back after extracting the exact proposal from the verified attempt.
2. Outside the writer, the server reads the original, reproduces the failure again and submits the original and proposal to the trusted checker. Its new file must pass the same checks and fit the review. The server stages immutable Git objects without a ref. A refusal fails the review step. An unavailable checker or Git failure is an infrastructure failure. Neither starts another model turn.
3. The second transaction revalidates the attempt, current authority, source and proposal digest. It saves the output and [opens the review](../src/kora/engine/repair_review.py) together. Only a committed review can make the staged commit reachable through its branch. Cancellation or revoked access during checking can leave unreachable Git objects. A crash before ref creation leaves no approvable branch. A missing ref invalidates the decision at response time. Do not recreate it automatically.

The [integration tests](../tests/team_authorization/test_local_repair.py) use actual Git, a Unix checker process and both Team listeners with a recorded model reply and Docker closure. They test one change to a test and a separate change to the repair graph. They do not qualify a container runtime or prove the reliability of other tests.

### Publishing after review

With a [publisher binding](architecture.md#publishing-an-approved-repair), the [scheduler](../src/kora/engine/repair_dispatch.py) advances one operation per pass before settling the marked run. The response to approval records the decision. It does not wait for GitHub.

1. Under the run lock, match one approved v2 review to the running job, graph version, request key, destination, checker, file, base, evidence and revision. Before reserving each write, recheck the graph account, the original one-hour deadline and the continuing authority of a reviewer distinct from the initiator.
2. Commit the reservation before calling the publisher outside the transaction. First request `publish` for the exact commit on a new branch. Only a saved creation proof from the pinned bot permits reserving `create` for one draft. The publisher must still hold the matching proof in memory. The scheduler saves a reply only against the unchanged revision and reservation.
3. The [installed scheduler](../src/kora/api/installed_worker.py) allows ten seconds per run in this pass, including reservation time. This deadline comes before the example's 24-second processing limit and the client's 30-second socket limit. A timeout or cancellation cannot undo a remote effect. Never repeat either write. An uncertain branch result ends publication. After an uncertain draft request, use only `lookup`. After a crash or a scheduler timeout during a write, allow one minute from reservation before closing an outstanding branch write as unknown or looking up an outstanding draft. A shutdown before lookup leaves it available to the next pass. A refused lookup, missing history or ambiguous result leaves creation unconfirmed.

A completed run can have an unresolved external action. Check [recorded actions](interfaces.md#inspect-external-actions) before taking further steps. The [offline tests](../tests/team_authorization/test_repair_publication.py) exercise revoked permissions, concurrent schedulers, lost replies and a crash between a write and its receipt.

### Personal step retries

The [retry policy](graph.md#retry-a-step-or-repeat-a-check) belongs to the pinned node. The engine checks the failure class, attempt number and policy after validating the worker's evidence. An eligible failure closes the old grant, records the failed attempt and queues a fresh attempt of the same node in one transaction under the run and capacity locks. Its input versions stay fixed. A new claim receives a new attempt ID and starts with no prior request, grant or receipt. The transaction keeps one capacity reservation for the replacement. Before granting or replaying a retry, Kora verifies a consecutive history of stopped, failed attempts with closed grants and matching input bindings. For each failed attempt, Kora rebuilds the single execution grant from its dispatcher row, including the process identity. It recomputes the grant history digest and checks it against the dispatcher and the verified attempt history. Its dispatcher receipt must identify the same attempt, dispatcher, execution domain, worker incarnation, lease generation and closing time. Every automatic retry needs permission under the pinned policy. For a Personal interruption, an explicit [operator decision](#resolve-an-interrupted-personal-attempt) can authorize one replacement. Restart applies the same checks. If Kora cannot verify a prior grant, the retry stays unclaimed and replay of a retry receipt or saved result returns HTTP 503. Cancellation or unconfirmed closure prevents a replacement.

Siblings retain their results. A join waits for the current successful versions. Only a successful attempt can supply artifacts, lineage and result usage. Run cost includes metered usage from failed attempts too. Once attempts run out or the failure is ineligible, the node fails and required successors become `upstream_failed`. A failed run has no partial result. The [restart test](../tests/api/test_personal_dag_retry.py) checks the selected versions and cost.

### Sequential personal agents

In the [CI triage graph](graph.md#check-a-draft-against-the-original-evidence), only the first agent starts ready. Its successful completion publishes a checked summary and session together and marks the run for scheduling. Failure leaves the second agent `upstream_failed` without an attempt. Cancellation stops further dispatch. Each turn has a separate grant, ephemeral session, usage record when available and closure evidence. Both agents share the existing single slot and use separate scratch directories.

[Admission and claim](../tests/engine/test_agent_chain.py) require the successful producer's published summary and matching session. The second attempt binds the summary version as `draft` and the node records the consumed version. Claim, replay and recovery recheck the current producer, artifact type, contract and checksums against the pinned release and saved validation. A restart between turns can resume from the published pair even when a newer release has become the default. It cannot replace an unresolved grant with a fresh execution.

The private API verifies the first sealed request, parameters, artifact contents and usage before dispatch. The second literal JSON request binds the producer path, attempt ID, version and summary digest. Its task stays literal. Kora appends the original data and the draft as one bounded JSON object marked as untrusted. It never evaluates templates in either value. The model can still be misled by the input. If the required content is missing, inconsistent or too large after claim, the worker records that no process started and closes the failed attempt.

Delivery rechecks the source and the sealed request. Publication checks the input binding under the run lock and writes a `consumed` lineage edge from each terminal artifact to the original summary. Only the terminal agent's verified summary is a run result. [Saved reads](../src/kora/standalone/agent_records.py) check both artifact pairs, sealed inputs and lineage, return usage in execution order and combine coverage using the weaker completeness and gaps from either turn. A missing or inconsistent source prevents a result.

## Branch readiness

The [readiness view](../src/kora/engine/readiness.py) orders instances by their data and control dependencies. During completion of the personal agent, the engine checks the saved expression facts against the pinned version and cuts the referenced fields from the verified summary and claim parameters. The [branch evaluator](../src/kora/engine/branch_selection.py) uses the existing typed CEL evaluator and its data and cost limits. The branch has no worker attempt.

Under the run lock, the engine records the consumed summary version, `branch_selection`, the `branch.selected` event and success in the same transaction. The excluded target becomes `skipped`. A failed producer leaves the branch and both targets `upstream_failed`. If projection or evaluation exceeds a CEL data limit, the branch fails with `cel_bound_exceeded`. Other evaluation errors fail the branch with `config_error`. Both targets become `upstream_failed` in either case. Admission, claim, replay and saved result reads check the current selection and summary version. Only the selected report consumes a command attempt. The result carries the original agent usage.

A branch owns only the direct targets named in its cases or alternative. Selection remains mandatory for those targets even with a permissive trigger rule. An ordinary control dependency on the branch counts toward the dependent node's own rule. A skipped target does not automatically skip a later join.

Personal branches stage each published input once per version before taking writer and capacity locks. Publication rechecks the version, attempt, storage reference, size and digest. If an unfinished sibling published since staging, Kora rolls back the transaction, reads the new artifact outside the locks and retries the same completion. Each retry must account for at least one previously unfinished producer. A changed source or corrupt payload fails verification. If an independent step succeeds after a branch fails, the final run event preserves the failure reason recorded on the branch.

### Two paths in one run

The [engine scenario](../tests/engine/test_join_readiness.py) uses one pinned version and one run on SQLite and PostgreSQL. Both sibling steps can satisfy their dependencies before either has an attempt. Each reservation counts against the node and runtime limits. Together they occupy one running run. A smaller worker can defer the second grant even when both reservations fit. The [independent runs exercise](verification.md#independent-runs) measures a separate run per target.

[Settlement](../src/kora/engine/dependency_settlement.py) and [admission](../src/kora/engine/attempt_admission.py) wait for all distinct data and control predecessors to finish, including for `one_success` and `one_failed`. The join then applies its own `trigger_rule` and requires every mandatory producer to have succeeded. In the generic engine, a failed or skipped producer can supply an absent optional input. A missing publication from a successful producer blocks admission. Bind published versions by input name and recheck them under the run lock before reserving an attempt. Competing admissions can queue the join only once.

The scenario uses the engine below the deployment checks, local worker evidence and fixture publications. It exercises both completion orders, reopening the database, cancellation, rollback and grant replay. Personal Claude Code, Codex and Pi graphs allow optional inputs from skippable branch paths at joins with `one_success` or `none_failed_min_one_success`. Only a skipped producer supplies an absent input. A failed producer blocks the join. Team installations reject these graphs with either harness.

Saved single-agent and weekly-report runs keep their original trigger rules. A legacy weekly report binds the summary in its sealed request and records lineage on the report. The named-input format also records the consumed version on the command and lineage on the receipt. Replay verifies each format against its own request digest, prompt, bindings and lineage.

For a [grouping report](graph.md#built-in-feedback-report), the service derives each position’s permitted topics from the producing agent’s output schema in the run’s verified graph version. When the schema declares any topic beyond `billing` and `delivery`, the service sends the choices alongside the inputs on the isolated command’s private standard input, within the existing 1 MiB limit. Original topics and their subsets keep the original input document. The service checks each position against the pinned schema when accepting output and reading saved results in both cases. Neither trigger parameters nor an agent response can supply the choices. Only the internal launch sets the worker argument. Direct module invocation still accepts only `billing` and `delivery`.

During a server-first upgrade, a local Team worker may still run the previous pinned script for the original grouping vocabulary, `matches`, `suggestions` or a two-source comparison. At seal the server reconstructs the full canonical request for the current revision and, only for those reports, can also reconstruct it for the previous revision. The worker’s digest must match the entire request. Any new topic in the pinned schema rules out the previous revision before launch, even if the answer contains only original topics. The server repeats the check against the sealed digest on input reads and completion, and records the matching revision in both artifacts and the command receipt. Personal and upgraded Team workers launch only the current script.

### Personal comparison

The [ticket comparison](graph.md#compare-two-independent-answers) admits exactly two independent agents with the same local harness and one terminal report. Both roots can be ready at once. The installed service executes them one at a time. Only the offline comparison test uses two worker slots with local replies. The team profile rejects the comparison.

Each node in this example gets one attempt within the existing lease and deadlines. Agents have up to 900 seconds each and the report command has up to 90 seconds. The run parameters and each agent configuration are separately limited to 64 KiB. Each agent starts in its own scratch directory. The trusted command receives at most 1 MiB on standard input and writes at most 256 KiB to `report.json`. Each slot uses its own grant, sealed request and result channel. The scheduler accounts for each attempt and keeps the run open until both agents settle. If either fails, the command becomes `upstream_failed` without an attempt.

Admission, claim and replay bind both mandatory publications by name. The [command request](../src/kora/engine/report_inputs.py) uses `kora.feedback.join.v1` for this shape. It binds the run, graph version, parameters, command attempt and script revision to a producer path, attempt, summary version and digest for each of `left` and `right`. Single-source requests retain their original format. Before launch the service checks both summary and session pairs, usage and sealed agent requests against the pinned run. An unavailable input closes the command attempt without starting a process. Publication rechecks the bindings under the run lock. Saved reads recheck the evidence, receipt and computed report.

### Subgraph execution

The [ordinary scheduler](../src/kora/scheduler/subgraphs.py) can opt into [subgraph execution](../src/kora/engine/subgraphs.py) for a promoted run. Its running sweep handles top-level wrappers, agents and commands. The personal service also uses this scheduler for [bounded bodies](graph.md#retry-a-step-or-repeat-a-check). A bound local Team worker uses the same limits for up to 32 nodes, typed inputs, branches, built-in transforms, feedback reports, retries and structured exports. The scheduler reads verified branch outputs through server storage. Inbox, recorded evaluation and Docker profiles keep their separate admission rules. Nested wrappers, wrapper overrides and body imports remain unavailable.

Under the run lock, acquire global, namespace, graph, runtime and applicable target locks in order. Check the pinned version and run deadline before advancing. Once dependencies permit, start the wrapper's clock and insert the first body in the same transaction. The wrapper stays running across iterations. A restart reads its saved number and the corresponding children. A missing child or a conflicting expansion blocks advancement.

A branch uses one settled local structured output and the run parameters. Read the payload outside the writer. Recheck the wrapper, source version, producing attempt, output contract, payload size and digest under the lock. Use the saved typed CEL sites for the boolean condition and any string failure reason. An ordinary route can finish the body. A selected `$fail_attempt` ends the iteration. The [versioned body policy](data.md#subgraph-iterations) permits another iteration only for a selected retryable failure within its limit. A failed condition evaluation is a configuration failure. Exhaustion fails the wrapper. A successful body succeeds the wrapper and makes downstream dependencies eligible.

The [dependency reader](../src/kora/db/dependency_reads.py) resolves a selected local name within the current iteration. If `loop@2.decide` selects `right`, only `loop@2.right` can take that route. Recheck the branch's consumed version against its producer. [IR010](../src/kora/ir/graph_links.py) forbids invariant branches and invariant direct targets. Only a successful invariant producer can supply its earlier output to a later iteration.

In a personal body a rejected check selects `$fail_attempt`. Its empty branch selection records rejection while independent steps outside the wrapper can still publish. Before expanding another iteration and when reading saved results, Kora verifies that each unselected success target was cancelled or skipped without an attempt or published output. The scheduler cancels unfinished siblings, rechecks their grant history and closure evidence under the capacity locks, and waits for their reservations to clear before expanding the next iteration or failing the wrapper. Exhaustion records `attempt_failed` and blocks downstream work. The [successful iteration](../tests/api/test_personal_dag_loop.py) binds the wrapper port to the terminal child's published version. The wrapper stores the binding without copying the payload. Claim and replay check the wrapper ordinal, physical child, port, contract and bytes. Later iterations read invariant outputs from iteration one with `reused_invariant` lineage. Only the successful iteration can supply a downstream consumer.

Run cancellation stops new work. The earliest run, wrapper or attempt deadline wins, with outer scopes first on a tie. Reaching the wrapper deadline fails it and cancels unfinished children. An undispatched attempt can release its reservation once the engine proves it never had a grant. A dispatched attempt keeps capacity until closure is verified. A retry waits for physical cleanup. The [startup lease sweep](../src/kora/scheduler/tick.py) marks uncertain execution for recovery. Replaying an active receipt returns its original grant. After a lease expires, workers that support recovery grants can obtain one in the same domain. Multiple dispatchers or incomplete shutdown evidence keep recovery outstanding.

## Personal extensions

The [Personal graph validator](../src/kora/ir/personal_dag.py) accepts four additional top-level local commands with named inputs and a checked output schema. Graphs supply data, effect declarations, module digests and local aliases. Only the machine owner installs trusted code or secret files. Team deployment rejects these Personal commands.

The [module runner](../src/kora/standalone/personal_steps.py) reads a private file by graph version and node, verifies SHA-256, and starts isolated Python through the normal process gate. Modules have local user privileges. A step receives only the secrets named in its configuration. The worker admits each value to the active diagnostic scope, supplies it via stdin, rejects matching raw and canonical output, then releases the scope. The idempotency key binds namespace, graph version, run, node and pin across attempts. Only read-only and idempotent steps can configure automatic retries. An evaluator has no secret aliases and emits one of four verdicts as data.

A [signal wait](../src/kora/engine/personal_signals.py) persists the subscription and absolute deadline before admission. No attempt holds capacity during the wait. The run lock serializes signal, cancellation and expiry. A matching event stores the validated observation, records the operator and wakes admission. Expiry records a timeout and the node fails on dispatch. Reload verifies the subscription and saved observation against the pinned command and output. A cancelled run stops admission.

The [offline publisher](../src/kora/standalone/personal_publication.py) constructs a simulated target and intent from pinned inputs. It verifies adapter replies. The [engine](../src/kora/engine/personal_publication.py) checks the current attempt on the top-level node and records the dry-run receipt in the output transaction. Its local identifiers and simulated commits confer no external authority. Telegram cannot verify readback. Result reads reconstruct the simulated outcome.

## Resolve an interrupted Personal attempt

An Operator may explicitly retry or fail a running Personal attempt after lease expiry. [Resolution](../src/kora/engine/run_cancellation.py) uses the cancellation revision and the same ADR-0021 proof of dispatcher and runner shutdown described below. The service observes outside the writer and revalidates under run and capacity locks. An active process, ambiguous identity, missing evidence, stale revision or elapsed deadline prevents resolution. Neither choice establishes the outcome of an external write.

Both decisions close the grant and record a failed infrastructure attempt. Failure advances normal dependency settlement. Retry atomically queues the next attempt with the original bindings and a fresh ID, up to three total attempts. Before claiming a replacement, verify the operator event against the old attempt, its closing time and the exact successor. Verify the retirement receipt and grant history as well. Replaying a decision for the same operator and revision returns its original receipt.

## Operator cancellation

Renewing a worker lease alone leaves the cancellation preview valid, including its remaining pages. The revision tracks the attempt's owner and lease epoch, grant history and its verification, claim source revision, execution and recovery state. A new grant or sealing a request invalidates the preview even when the list of affected attempts stays the same.

The [run cancellation transaction](../src/kora/engine/run_cancellation.py) takes the run lock, checks live namespace grants and compares the [preview revision](interfaces.md#cancel-a-run). It acquires capacity locks before changing state. The request event and logical cancellation commit together. The earliest run, active wrapper or attempt deadline takes precedence through commit. A preview that crosses an unprocessed deadline is stale. Once the scheduler records the timeout, a fresh cancellation preserves the prior timeout cause. The scheduler still owns target release.

A grant, an execution handle or an uncertain runtime keeps the reservation charged. For an installed top-level attempt, Kora checks closure evidence whether the worker’s final heartbeat arrived just before cancellation or arrives afterwards. The engine checks the original live lease, single dispatcher, verified grant history, request binding and runtime evidence before closing the attempt. It preserves usage and closure evidence without publishing late output or inventing a worker result. Incomplete evidence or multiple dispatchers leave the attempt in recovery. A no-runner receipt requires both an absent execution handle and an absent prior observation, including when the request was already sealed.

The [personal worker](../src/kora/engine/worker_claim_poll.py) accepts only the first execution grant. When its service dies, the [lease sweep](../src/kora/engine/lease_recovery.py) records uncertain execution and keeps the attempt charged. Restarting the service leaves the API available and never repeats the interrupted work. An operator can use `kora cancel` to close the run.

For a [cancelled personal attempt](../src/kora/engine/personal_recovery.py) with one expired grant, the service verifies the original dispatcher has exited on the same host and boot. Before launch, the worker must seal the request, reserve the grant in the private registry, receive a heartbeat and register the process before opening its gate. The [local observer](../src/kora/standalone/personal_recovery.py) checks whether launch was possible and, for a registered process, verifies that its leader and process group have stopped. It observes outside the database writer. Under run and capacity locks the engine rechecks the grant, incarnation, request, heartbeat and cancellation before recording retirement and releasing the slot. A live group or ambiguous evidence keeps the reservation. The worker rechecks outstanding cancellations on later polls. This establishes shutdown only. The result and any external effects remain unknown.

A worker rechecks the exact grant after a refused seal and before dispatch. When cancellation precedes launch, it records a no-runner receipt and dispatcher closure if its local registry supports them. If the team harness has already started, a cancelled dispatch requires the supervisor to confirm process shutdown, sweep the execution domain and record runtime and dispatcher closure before polling again. Without that proof, the reservation stays charged. The embedded worker retires only the matching private claim, descriptor and report channel. When cancellation commits between closure and completion, the worker endpoint returns a non-retryable `API002` with reason `grant_cancelled` only for the same worker, dispatcher, incarnation, domain, lease epoch and sealed request digest. The worker discards the late result and continues polling. Other conflicts remain failures.

### When Docker capacity remains charged

Check `kora cancel run_ID --namespace default --preview --json` in the run’s namespace. This [preview](interfaces.md#cancel-a-run) makes no changes. Read `outstanding_attempts` even when the run says `cancelled` or `affected_attempts` is zero. Work already stopping can still hold a slot.

With one grant, verified runtime and dispatcher closure can settle a cancelled attempt. After a crash, a replacement can retire the original container and volume under a recovery grant. [Multiple dispatchers](#docker-worker-closure-contract) still keep the attempt charged. A lost create response can also leave execution uncertain. Resource absence alone cannot authorize reuse.

If recovery leaves the count outstanding, keep the reservation and preserve the worker registry and control-plane records. Escalate privately to the installation owner and Kora maintainers with the namespace, run ID, available attempt IDs, worker and execution-domain IDs, timing and outstanding count. Exclude tokens, prompts and raw logs. There is no supported manual release in this workflow. Do not delete registry entries, edit dispatcher rows or relaunch the work to clear the slot.

## Implementation anchors

- [Run promotion](../src/kora/engine/run_promotion.py), [attempt claims](../src/kora/engine/attempt_claims.py), [lease recovery](../src/kora/engine/lease_recovery.py), [completion](../src/kora/engine/completion.py) and [retry policies](../src/kora/engine/graph_retry_policies.py).
- [Local supervisor](../src/kora/plugins/runtime/local/supervisor.py), [registry](../src/kora/runner/registry.py) and [GitHub integration](../src/kora/plugins/vcs/git/github.py).
- [Claim test](../tests/engine/test_first_grant_and_replay_are_complete_and_replay_is_read_only.py) and [publication refusal tests](../tests/plugins/vcs/test_github_change_request_refusals.py).
