# Data and evidence

## Which identity answers the question?

| Question | Identity | Lifetime |
| --- | --- | --- |
| Have we already accepted this delivery? | Idempotency key within its request scope | One receipt per accepted request |
| Who or what started the run? | Authenticated caller or configured trigger | Recorded at submission |
| Which account ran the graph? | Graph service account | Retained with the run history |
| Which procedure did we use? | Graph version and frozen contracts | Fixed for the run |
| Which item is the run about? | Target key within the namespace | At most one binding per run |
| Which invocation is this? | Run ID | All work for one accepted invocation |
| Which branch or item? | Node instance within the run | Includes expansion and subgraph context |
| Which execution consumed resources? | Attempt ID | One submission, including its failed or uncertain outcome |
| Which bytes were checked? | Artifact version, type revision, producer and digest | Immutable once accepted |
| Who can act now? | Principal and current grant | Can expire or be revoked without changing history |

ADR-0014 and ADR-0019 allow multiple runs for one target. A run can bind its key at start or from a designated output. Validate a present value, distinguish an absent optional key and never reassign a bound key. For output binding, accept the complete output set and target together. A failed validation cannot leave a half-published result. The key supports navigation and grouping. It does not authorize reads or deduplicate starts.

Two graphs in the same namespace share a target when they use the same key. At submission, `graph.overlap` governs concurrent runs of one graph. At admission, `target.on_active` defaults to `allow`. With `defer`, a run waits until other runs release that target, including holds for unsettled work. Use `overlap: allow` with `defer`. Runs without a target key skip this check.

## Stored records

The metadata database holds graph versions, runs, instances, attempts, bindings, transitions, receipts, approvals and accounting. The artifact store holds retained content. The execution registry and supervisor journal describe physical work that may still be running. Diagnostic logs are insufficient to reconstruct any of them.

On final shutdown, the [database](../src/kora/db/connection.py) clears each engine's compiled statement cache after disposing its pool. A route can retain the closed database. Its compiled queries can be released as soon as the last unit of work leaves, even if the caller's close deadline expired earlier. SQLite has separate reader and writer engines. PostgreSQL shares one engine for both roles.

Each [run deadline check](../src/kora/engine/expiry_reads.py) reads the admission record and the matching run in one statement. It checks the scope, byte limits and receipt binding again on every read. On SQLite, [worker claim reads](../src/kora/db/worker_claims.py) check the row width and requested fields once before returning any fields. The row identifier used for that lookup stays inside the statement.

SQLite admission, claim, grant history and expiry queries reuse the SQL expressions for row widths and inline markers. Each statement still evaluates them against the current rows with the applicable byte limits. Writes that reserve space for replacement fields calculate the projected row width separately.

When a [DAG read](../src/kora/engine/agent_records.py) checks multiple completed steps, it builds the artifact and [attempt usage](../src/kora/db/worker_usage.py) queries once for that read. Each step still reads and validates its own rows. The usage query checks the namespace through the attempt, node and run each time.

[Dependency checks](../src/kora/db/dependency_reads.py) for ordinary top-level steps and [mapped item checks](../src/kora/engine/fan_out.py) reuse parameterized SQL statements. Every check binds the current arguments and reads the current transaction's rows. A change made earlier in the same transaction is visible to the next check.

For a [saved output](../src/kora/standalone/agent_artifacts.py), check the storage reference, size and payload digest on every read. Decode the stored JSON for a structured output, agent session or command result once. Validate its shape and limits, encode the checked value and require an exact match with the stored bytes. Return that value to the caller.

After byte admission, the [graph value reader](../src/kora/db/graph_values.py) can use the standard JSON codec when it rejects duplicate names and nonfinite numbers and reproduces the exact compact ASCII input. A literal DEL or a number that could expand when encoded goes through the budgeted reader. The [iterative codec](../src/kora/ir/graph_json.py) also handles deeply nested values, large integers and refusals. Each graph version read verifies the digests again.

The [engine](../src/kora/engine/graph_types.py) uses the same codec choice when decoding admitted graph and contract sections for claims, scheduling and artifact projections.

Each [output inventory](../src/kora/engine/graph_output_inventory.py) build or read verifies the exact graph and type texts together once. Outputs share the decoded graph and type records within that operation. [Schema preparation](../src/kora/engine/graph_schema_preparation.py) checks the exact source pair, decodes fresh type records and prepares each structured output against the installed bindings on publication or the saved policy on read. Only successfully validated reference-free inline schemas (`SchemaCounts.references == 0`) can reuse validation by exact canonical `render_object` text. The operation keeps at most 64 keys with a total size of at most the graph text plus 4,096 bytes. Other schemas receive direct validation.

[Native outputs](../src/kora/engine/graph_native_outputs.py) of the same type can reuse derived text after each path's role and built-in revision checks. Each operation loads and verifies the published agent session view anew when needed. Every output keeps its own path, contract and digest. A read compares the complete saved text with the reconstructed inventory.

The iterative reader uses one string decoder per `ObjectReader.object()` call, including nested objects and arrays. Writers charge every key against the byte budget. Escaping preserves the identity of an ASCII key. For other keys, writers compare decoded names so a surrogate pair and the equivalent Unicode character cannot create duplicate fields.

ADR-0018 freezes the relevant type definitions and schema closure with the deployed graph. Save each attempt's exact input versions and nonsecret request independently of the latest node outputs. Keep dispatch credentials, rotating leases and observations separate from the semantic request. A later provider upgrade or retry must not reinterpret earlier results.

### Output inventory limits

Build and read use two independent counters, each bounded by the caller's output context limit (4 MiB for [deployment](../src/kora/api/graph_deployment_limits.py)). Let `I` and `T` be the compact ASCII lengths of the graph and type contracts, `N` the output count, `P` the sum of encoded path lengths, `B` the inventory length and `V` the published view size times the number of agent sessions.

- The encoded context costs `(1 + min(N, 2)) × (I + T) + 2P + 2B + V`. Capture the sources once. Allow one source pair for an active output and a second for reuse across outputs. Charge paths for sorting and decoding. Count both the saved and derived inventories, including every path, contract, digest and separator. A build reserves the comparison copy before returning.
- Source work costs `min(F, (N + 1) × I + T) + N × T + P`. The fixed cost `F` starts at `4I + 3T`. The four graph passes cover admission, the schema and type document reads and decoding for path lookup. The three type passes cover capture, decoding and verification. Add `I` once if the graph has subgraph exports to check. Charge each output for scanning the types and decoding its path, even when it reuses native text.

The previous read charged `(N + 1) × (I + T) + 2P + 2B + V`. The encoded context stays equal for zero, one or two outputs and falls for larger inventories. Reserving the per-output type scans leaves at most `(N + 1) × I + T` of the former source charge for fixed passes. Thus neither counter can exclude a previously admitted inventory. The [projection reader](../src/kora/engine/graph_projection_paths.py) still reserves eight output context passes. The [execution reader](../src/kora/engine/graph_execution_contract.py) and [publisher](../src/kora/api/graph_execution_preparation.py) still reserve schema scratch for one preparation at a time and work for up to one preparation per digest. These are logical limits, independent of process memory measurements.

### Repair publication records

A local repair with publication enabled includes `destination` in the reviewed form. Its values are strings, including the numeric IDs. The form digest and v2 revision bind that destination and mode. The separate intent SHA-256 covers canonical JSON containing the typed target and source, including the approval ID, revision, local repository, branch, base, candidate SHA, path and diff and replacement digests. The operation and fresh transport nonce can change without changing that intent.

The [resolved wait observation](../src/kora/engine/bound_approval.py) stores optional version 1 `repair_publication` alongside `draft_action`. The former records the stage (`publishing`, `published`, `creating`, `lookup` or `closed`) and the bot account ID once branch creation is confirmed. The latter carries the intent digest, observation time, attempt markers and latest public outcome. A reservation starts as `unknown`. Closing it prevents further writes even when no PR number is available. Neither record changes the approval, its local service identity or its revision. No new table or credentials are needed in the database.

### Protected releases and trial definitions

The [installation command](interfaces.md#stage-a-team-release-candidate) appends one row to `graph_protection` and an audit event in the same transaction. Each change takes the global, namespace and graph locks, then locks the graph row. The global revision increases even on deactivation and reactivation of the same A. The server checks the latest revision of the named graph, the active default and its deployment digest. Exact command replay leaves the row untouched. The journal stores the baseline, profile, suite and rules digests and a digest of the validated settings. Keep the settings themselves with the installation owner.

The [lookup](../src/kora/db/protection.py) reads one row from the end of the primary key for global ordering. For a particular graph it seeks to the last key at or below the requested ID in the unique `(graph_id, revision)` index and checks ID equality. This [bounds the search](../tests/db/test_protection_migration.py) even when a different graph has many newer revisions. Publication and default writers check the durable guard under the graph lock. A stale server cannot use missing local settings to bypass that guard.

Register a trial in `release_candidate` with its own ID and per-graph number, a foreign key to the exact protection revision, the original team owner, timestamp, canonical ASCII IR (up to 128 KiB) and digests. Hash the sorted JSON definition without the literal prompt and source digest for compatibility. Combine that shape digest with the prompt digest for uniqueness across revisions. Identical replay checks the stored IR and all digests. Read only the latest 32 receipts by graph and number. Serialize registration and capacity checks with the namespace lock.

Keep this private definition and its provenance with release history across restarts and deactivation. Use synthetic examples only. Registration stores no input cases, outputs, artifacts, provider credentials or transcripts. Existing retention periods apply unchanged. Registration creates no `graph_version`, read admission, run, trigger binding or capacity charge.

Proposing a [recorded plan](evals.md#paired-staging-evaluations) revalidates the candidate and attaches a `trial` graph version through the publication writer. The trial stays outside the active catalog, default fallback, cap source, explicit launches and schedules. The partial `ix_graph_version_released` index uses the same constant non-trial predicate as the lookup. It preserves retired-version behavior and bounds the seek even with an unbounded tail of trials. Each graph accepts up to 32 plans per selection revision and one per candidate in that revision.

`eval_suite` preserves the first submitter for a suite digest. `eval_plan` stores the frozen synthetic document, state, confirmation and operator. `eval_job` serializes active work per graph. `eval_observation` binds each slot to a unique run and a fingerprint of the settled evidence. It stores no duplicate answer payload. Ordinary run retention applies. Report access ends at the earlier of 30 days and the configured transcript or artifact limit. The synthetic definition remains part of the installation's private history. Missing retained originals block release.

The checked graph stores two small inline versions on `quote_source` in `artifact_version`. The structured report identifies the run, source paths, input digest, consumed summary version, summary digest and first match. The system receipt records the closed built-in. Both reference the same summary through `artifact_lineage`. The review and branch bind exact consumed versions. The message stays in the original run inputs. Events and approval forms carry identifiers and digests without copying the message or quote.

`eval_action` stores replay keys, request digests and receipts. Each accepted action writes a team audit event in the same transaction. Release atomically activates the trial, selects its number and appends the next protection revision. Rollback selects the exact previous active version and appends another revision. Both preserve the installation settings digest. An A to C to A round trip invalidates every plan pinned to the old revision.

### Subgraph iterations

The [retry policy reader](../src/kora/engine/graph_retry_policies.py) reconstructs the saved section from the pinned graph. Existing `kora.disabled-retry-policies.v1` records retain their one-attempt limit. The opt-in `kora.subgraph-retry-policies.v2` interpretation permits up to 100 fresh attempts on a referenced top-level body. Only `attempt_failed` can request repetition, subject to `non_retryable`. This interpretation leaves node, wrapper, infrastructure and provider retries disabled. The worker receives the existing disabled node policy.

Personal graphs with additional node attempts use `kora.personal-retry-policies.v1` in the same section. It pins the [bounded node policy](graph.md#retry-a-step-or-repeat-a-check) and allows a bounded body policy alongside it. Infrastructure and provider retries stay disabled. Each physical attempt has its own row. On success the personal wrapper records the exported child version by port in `consumed_versions`. Existing saved graphs and SQLite tables require no migration.

The wrapper's `node_instance` holds the current `subgraph_attempt`, original start and latched expiry. Each new iteration creates fresh local paths such as `loop@2.find`. A successful invariant stays at its first path. A wrapper has no physical attempt. Branch selections contain local target names, with an empty selection for the reserved failure action. The branch also records the exact consumed version. A physical attempt retains its immutable input bindings. On successful body completion, its outputs link to those inputs through `artifact_lineage`, using `reused_invariant` for an earlier invariant version and `consumed` for same-iteration inputs.

### Schedule records

The existing `trigger_binding` row for a [weekly schedule](interfaces.md#schedule-a-weekly-report) uses the graph ID as its binding ID and `cron` as its kind. Version 1 of `spec` binds the namespace, graph, initiating identity, personal or team mode, schedule settings, original canonical parameter JSON as text and request digest. The text preserves numeric kinds on both databases. It is private configuration retained while paused and replaced on a settings change. Each change increments `binding_revision`. A paused row has a null `next_fire_at`. Editing a paused schedule preserves that state until an explicit resume computes the next occurrence from the updated settings.

[Advance the cursor](../src/kora/db/cron.py) with the UTC fire instant. Its key is `cron:<internal version ID>:<UTC instant>`. A space between the ISO date and time keeps this key outside the visible ASCII keys accepted by manual triggers. Version 1 of `observation` points to the exact event for the last outcome. Read that event within the namespace and binding. A run and its receipt must agree on `kind` (`manual`, `cron` or `webhook`) at promotion. A scheduled receipt uses internal authentication and the same versioned request digest and bounded outcome as a manual start. A rejected occurrence has only a `trigger.rejected` event and cursor. Keep parameters out of events and receipts.

### Webhook receipts

[Webhook bindings](interfaces.md#receive-a-local-webhook) use `trigger_binding` with kind `webhook` and a stable generated ID. Version 1 of the specification records the namespace and graph IDs, owner, credential ID, team mode and the public binding view. Updating the identity or pause state increments the revision. A webhook has no schedule cursor.

The [receipt key](../src/kora/engine/webhook_start.py) contains the prefix `webhook:`, one space, the binding ID, a colon and the SHA-256 digest of the sender's delivery ID. The manual and weekly key spaces remain separate. Commit the accepted run or overlap skip together with the `inbound_event` receipt. Its authentication kind is `hmac` and its payload is empty. Retain the compact outcome, binding ID and canonical request digest independently of the input body and any short-lived response cache. Neither timestamp nor signature affects replay identity. At promotion verify the stored trigger, receipt, authentication kind, binding ID and overlap policy against the accepted release.

For [labelled checkout repairs](architecture.md#receiving-a-checkout-repair-request), derive the delivery ID as `repair-` plus the lowercase SHA-256 of canonical JSON with two fields, `repair` (the manual repair key) and `label` (the complete label record). Keep the two raw ULIDs as strings and the six GitHub identifiers and counters as positive signed 64-bit integers. The GitHub delivery UUID is deliberately absent. A redelivery or a new label event for the same pins resolves to one webhook receipt.

The commit review form stores the eight fields in `request`, converting the integers to decimal strings to preserve precision in browsers. The `repair.form` digest covers that request and the optional publication `destination` together. The [decision check](../src/kora/engine/repair_plan.py) reconstructs the receipt key and compares the run trigger, its creation event, the initiating owner and the HMAC receipt. No GitHub event body, signature or additional delivery ledger is stored.

### Custom trigger bindings

The [Team trigger engine](../src/kora/engine/custom_triggers.py) accepts installation-provisioned bindings for trusted [sensor adapters](../src/kora/protocols/trigger.py). A version 1 `trigger_binding` specification with kind `custom` pins a namespace, graph, active version, graph account revision, initiating operator and credential ID, provider, mode, sender list and delivery limits. A new target needs a new binding ID. The installation resolves a separate secret by binding ID. Preflight checks the enabled binding, current authority and provider. It verifies that the secret is nonempty and belongs to the current live scope without reading its contents into the engine. The engine exposes one poll tick and one webhook delivery. Scheduling and public management routes are outside this slice.

The adapter authenticates its source and assigns a stable delivery key and origin. The engine caps raw webhooks at 256 KiB, accepts only production events from listed senders and validates parameters against the pinned graph. Routing belongs to the graph's CEL branch. The [offline examples](../tests/team_authorization/trigger_adapters.py) verify HMAC over exact bytes and read a queue by offset.

Custom starts use the existing pinned manual start and receipt format. The internal key combines `trigger:`, a space, the binding ID, a colon and the SHA-256 digest of the delivery key. The space excludes caller-supplied HTTP keys. An identical retry returns the original run ID. Changed parameters for the same delivery fail. The writer locks the binding and rechecks the operator, worker and graph account before accepting or replaying a start.

A poll adapter returns at most the configured number of events, each with its own next cursor. It must support rereading from the supplied cursor until Kora advances it. Each successful start or replay commits its cursor in `last_fired_key` and increments `binding_revision` in the same transaction. A stale poll cannot overwrite a newer revision. An interruption leaves the first uncommitted event available for the next tick. A refused start also leaves the cursor in place.

### Artifact handling

Graphs inherit namespace retention defaults (ADR-0007). By default, transcripts and artifact payloads expire 30 days after the run finishes. Keep run metadata, provenance, usage and reference-only artifacts such as `VcsRef` indefinitely. Cleanup must delete expired payloads while retaining their records.

Personal and team reads use the [version 1 snapshot](../src/kora/db/retention_reads.py) saved on the producing run. A period ends at `finished_at` plus the specified number of 24-hour days, including the exact cutoff. A zero-day period ends at completion. `forever` has no cutoff. An unfinished run has no age-based expiry. Historical runs with a null `retention_version` retain their previous availability checks. New namespace or graph settings never supply a missing snapshot.

Apply `transcripts` to `AgentSession` and `artifact_payloads` to structured outputs, command results and their previews. Artifact lists, details and lineage show an otherwise present payload as `expired` according to its own run. A caller with result access sees no preview source after expiry. Without that access the preview stays redacted.

A verified result needs the answer and its evidence. When verification uses an agent session, the earlier cutoff applies. A run with only commands uses the artifact period. A successful run whose required payload expired or is explicitly marked missing returns 404 (`API001`) and compares as `missing`. A missing file or integrity failure for a payload marked present still returns 503 (`API011`). Check expiry again after reading the evidence. The separate evaluation plan deadline can close a report while its run is still readable.

These read checks leave stored rows, inline copies and shared objects untouched. Physical cleanup of shared artifact objects remains unimplemented. [Team Git patches](#team-git-patches) have dedicated rows and a separate deletion schedule. It must account for every owner, in-progress publication and recovery hold at the same storage address before deleting shared bytes.

When [publishing agent and command outputs](../src/kora/engine/agent_records.py), verify the size and SHA-256 digest of each payload against its storage reference. For a `StructuredOutput` summary or report, store the complete JSON value in `artifact_version.inline` if it fits the [preview limits](interfaces.md#inspect-artifacts-and-lineage) and the database can represent it. Leave the column empty for other outputs. Treat the copy as payload content and clear it with the payload during cleanup. The [detail reader](../src/kora/db/artifact_reads.py) only selects preview content while the payload state is `present` and the caller has result access.

The [artifact documents](../knowledge/specs/artifacts/) include machine-readable revisions, schemas, examples and comparison vectors. Use them with the [artifact type providers](../src/kora/plugins/artifact_type/).

| Value | Use |
| --- | --- |
| `VcsRef` | Identify the repository and concrete revision. Preserve the original push result separately from later PR observations |
| `CommandResult` | Record the executed check and its exit status. Report the protected inputs and any revision it verified |
| `StructuredOutput` | Check the value against the saved effective schema before a downstream expression can consume it |
| `AgentSession` | Retain provider and session evidence subject to content permissions and capture limits |
| `PreviousAttempt` | Identify prior evidence for a retry without changing or taking ownership of the original |

[VcsRef validation](../src/kora/ir/vcs_ref.py) checks the shape of all fields before enforcing the combined 524,288-byte UTF-8 limit on changed paths. An invalid path or principal still reports a shape error even if earlier paths already exceed the byte budget. A path component may start with a dot, but it cannot be empty, `.` or `..`.

In the [weekly report](../examples/weekly-report/graph.py), the report and command receipt bind to the sealed request, the source summary version and the checked Python module. The local receipt uses that module's SHA-256 for both revision fields. There is no Git checkout. The command emits its report in a file, with empty stream captures.

Bind every upload to its producer, destination, declared size and content. Reserve capacity before receiving data. Accept equivalent replays and refuse substitutions. Verify completion before exposing a durable reference. Keep staged data charged until the store confirms release. A clean workspace can be removed once its owner has stopped and all required evidence is durable. Never discard a live registry, shared cache or unresolved journal as scratch.

For a one-part local publication, [verify the receipts](../src/kora/plugins/storage/receipts.py) for one retired stage in one control read transaction. Hold the root lock and the stage lease through directory synchronization. Check the store, stage, reservation, operation IDs, arguments, request digests and settled results against the issued operations and their replies. Read at most five expected receipts and one extra row to detect overflow. A promotion marked ready or credited with creating the object must record its inode. Reusing an existing object can finish without preparing a new file.

Every acknowledged operation requires a receipt. The local writer tracks registration of each write, seal and promotion. It can omit a failed attempt only if it saw no existing receipt and either never started the insertion or confirmed that the insertion transaction was still open on failure and closed without committing. If the commit outcome is uncertain or the reply was lost after commit, the receipt remains mandatory even when it is already missing at retirement. A missing required receipt, duplicate, unexpected row or change to the mutation set since retirement blocks release.

Retirement and release [rebuild the mutation set](../src/kora/plugins/storage/state.py) for any stage from at most 22 receipts. The same limit applies when inspecting a stage before cleanup or counting retained bytes. A 23rd row signals corruption. Before returning data, SQLite checks for nonempty text of at most 256 bytes per operation ID or semantic key and 16 KiB per JSON field. Stage observations allow SQL `NULL` for a pending result or absent file details.

The [release transaction](../src/kora/plugins/storage/local.py) takes the stage lease again and checks that each receipt key matches its stored operation ID. Each observation must match the operation, have settled and have closed all effects. The store compares the current mutation set with the observed digest before advancing the durable epoch and deleting the stage and its receipts. Each write keeps its own synchronization and recovery barriers. Other callers can still observe a single operation.

The local store uses nonblocking file locks. The owner explicitly unlocks before closing its descriptor so a copy inherited during a concurrent process launch cannot cause a spurious `storage_busy`. A child closes its copy without releasing the parent's lock.

The [local provider](../src/kora/plugins/storage/local.py) closes the source even when a replay supplies different bytes. Once the caller handles the refusal, the completed job must release its input buffers without waiting for cyclic garbage collection. On Linux, the [filesystem check](../src/kora/plugins/storage/native.py) reads the mount table in chunks of up to 64 KiB. It still rejects tables larger than 1 MiB and requires the complete set of matching entries to identify ext4.

### Attempt evidence

A [trace](interfaces.md#inspect-an-attempt-trace) belongs to one physical attempt. A retry gets a new ID even if it reuses the same inputs. Read the sealed `attempt.execution_request` against its original digest, storage version, pinned render profile and bindings. Keep the original bytes intact. Never reconstruct a previous request from the current graph or infer a rejected answer from a successful retry. An attempt can have a prepared request and no published `AgentSession`. Raw output and normalized turns require a separate [capture](attempt-trace.md). The engine stages immutable bytes outside the writer transaction. Only the transaction that accepts the attempt can publish the reference. Staging or rollback can leave unreferenced objects. Physical cleanup is separate from read-time expiry.

For requests, diagnoses, raw outputs and turns, apply the **earlier** of the producing run's frozen `transcripts` and `artifact_payloads` cutoffs. Check both before and after storage I/O, including on failed and cancelled attempts without a published session. An unfinished run has no age cutoff. If it finishes during a read, apply the [saved policy](#artifact-handling) at the second check. Expiry includes the exact cutoff. A malformed snapshot fails closed. Existing legacy null-version rules still apply.

After [authorization](trust.md#attempt-trace-access), an outline can distinguish expired or explicitly missing evidence from an uncaptured section. Withhold expired content including any inline diagnosis. An integrity failure or unreadable object marked present fails the read. Retention checks do not delete shared objects or change historical event and cost records.

### Versioned S3 object checks

The optional `s3` extra pins the async client selected by ADR-0013. The internal [object adapter](../src/kora/plugins/storage/s3_objects.py) copies an already verified local object for isolated testing. The trusted caller supplies a dedicated versioned bucket, stable installation identity, namespace, source reference and bytes. Use a distinct installation identity for each physical store. The object key includes a namespace-specific prefix and the payload digest. A single conditional write includes the destination address and source reference digests. Reopen a copy only after reading the exact returned version and checking its metadata, version, size and SHA-256. The returned `ContentRef` binds the source and observed object version. A replacement at the same key invalidates the reference even if the bytes match. The check accepts only nonempty payloads within the 4 MiB agent session limit.

The adapter exposes namespace-scoped `identity`, `exists` (via `HEAD`), `delete`, and bounded `list_objects` (returning a `StoragePage` kept within `MAX_STORAGE_METADATA`). `delete` checks the current object incarnation with `HEAD` before calling `DeleteObjects`, so a TOCTOU window remains between those two requests because S3 `DeleteObjects` has no conditional incarnation check. On versioned buckets an unversioned `DeleteObjects` request writes a delete marker and does not purge underlying object versions. The adapter still has no provider entry point or retention authority. Cancellation, timeout and response loss leave the remote outcome unknown. After a conditional conflict the copy call can verify the current version and issue a new reference. This does not establish the outcome or closure of a prior write. Keep S3 selection closed until the provider passes [storage verification](verification.md#component-checklist), including durable creator attribution, bounded staging and reconciliation of late writes and deletes across restarts.

### Installed PostgreSQL transactions

The installed scheduler and team credentials enable the [shared migration lease](../src/kora/db/shared_migration.py) on their database handle. Each writer, reader and snapshot checks the primary backend for a pre-existing hold and tries the migrator’s single bigint key once in shared mode. A granted or queued exclusive request prevents entry. Check the revision, team tables, graph default, webhook binding, artifact read indexes, namespace run index, protection, evaluations, experiments and attempt traces (`team_authorization_available`, `graph_default_available`, `webhook_binding_available`, `artifact_reads_available`, `run_list_available`, `protection_available`, `evaluations_available`, `experiments_available` and `attempt_traces_available`) under the lease. End setup before opening the application transaction. Keep the same session through commit or rollback and verify the unlock before returning it to the pool. Invalidate an uncertain session. Verify retirement on a fresh backend before releasing its capacity. If verification fails, refuse further work on that database handle. The exclusive Alembic path retains its five-second wait.

For `ck_team_token_purpose` on `team_token`, the catalog check accepts exactly two forms of the PostgreSQL 16 `pg_get_constraintdef` output. On a newly migrated database, PostgreSQL shows a cast of the array containing `cli` and `mcp` to `text[]`. After restore, PostgreSQL can show the [equivalent cast](https://www.postgresql.org/docs/16/sql-expressions.html#SQL-SYNTAX-ARRAY-CONSTRUCTORS) to `text` on each element.

Use direct connections to one authenticated primary. Every DDL participant must take the exclusive key through settlement, including autocommit work. Drain serving before uncoordinated maintenance, restore or cutover and verify the installation before resuming. The lease cannot detect arbitrary DDL or certify a restore. Raw database handles remain available for provisioning and inspection of old revisions. SQLite retains its existing file custody, transaction and upgrade checks.

### Ordering and migration

A client following one run needs a stable event order across restarts. Store domain events with the transition. Never infer order from display timestamps. The scheduler, claim poller and completion writer in a running service share one monotonic ID generator. A claim follows its queue entry even if both use the same millisecond. Existing event IDs stay unchanged. Use a scoped cursor and preserve explicit errors for gaps or incompatible history.

The [ordinary migration chain](../src/kora/db/migrations/versions/) goes from `first_claim_catalog_0035` to `team_authorization_0036` on SQLite and PostgreSQL. That step adds five empty tables. Existing identities, API tokens, graph versions, run receipts, outputs and events stay in place. A legacy run has no execution account binding. Never derive historical permissions from current membership.

The next ordinary revision [`graph_default_0037`](../src/kora/db/migrations/versions/0037_graph_default.py) adds one empty table on both databases. A row in `graph_default` selects a version by graph ID and number. Its primary key allows one choice per graph and its composite foreign key requires the version to belong to that graph. With no row, the highest stored number wins, including for graphs created before the upgrade. A new publication clears the choice in the transaction that saves the version. Reusing a release leaves it untouched. Selection never rewrites a version, a schedule or a run. Capacity calculations retain their existing version rule.

Revision [`webhook_binding_0038`](../src/kora/db/migrations/versions/0038_webhook_binding.py) adds nullable `webhook_name` to `trigger_binding` and a unique index on graph ID and webhook name. Existing rows keep null names on both databases. Weekly schedules and saved releases retain their IDs, configuration and history.

Revision [`artifact_reads_0039`](../src/kora/db/migrations/versions/0039_artifact_lineage_reads.py) adds two secondary read indexes on both databases: `ix_artifact_version_run_status_id` on `artifact_version (run_id, status, id)` for keyset-paginated run artifact lists, and `ix_artifact_lineage_consumed_input_artifact` on `artifact_lineage (consumed_artifact_version_id, input_name, artifact_version_id)` for downstream lineage traversal. Existing rows and `ix_artifact_lineage_consumed` remain untouched.

Revision [`run_list_0040`](../src/kora/db/migrations/versions/0040_run_list.py) adds `ix_run_namespace_created_at_id` on `run (namespace_id, created_at, id)`. SQLite and PostgreSQL can scan the index backward within one namespace to return the newest runs first, breaking timestamp ties by descending ID and stopping at the page limit.

Revision [`graph_protection_0041`](../src/kora/db/migrations/versions/0041_graph_protection.py) adds two empty tables on both databases. Existing graph IDs, defaults, active versions and account bindings stay in place. No graph becomes protected by migration. Stop old writers before upgrading and restart with the new application. SQLite requires the ordinary upgrade lease.

Revision [`team_evaluations_0042`](../src/kora/db/migrations/versions/0042_team_evaluations.py) adds five empty evaluation tables and the partial release index on both databases. Stop old writers and apply the ordinary upgrade before enabling the stand. Migration changes no default, protection revision or authority.

Revision [`team_experiments_0043`](../src/kora/db/migrations/versions/0043_team_experiments.py) adds the [series, ticket and action tables](../src/kora/db/experiments_v1.py). Upgrade with previous writers stopped. The ordinary SQLite upgrade checks the predecessor and exclusive lease. Both databases check the protected and evaluation catalogs before adding empty tables. Existing runs and defaults remain unchanged. A unique trial prompt per graph carries the [release gate](experiments.md) across plan IDs. A ticket digest, series slot, run and action key each bind at most once.

Revision [`attempt_traces_0044`](../src/kora/db/migrations/versions/0044_attempt_traces.py) adds an empty [`attempt_trace` table](../src/kora/db/attempt_traces_v1.py). Stop previous writers before upgrading. SQLite requires the ordinary upgrade lease and PostgreSQL requires the exclusive migration lease. Both verify the protection, evaluation and experiment catalogs before creating the table. Recorded worker checks continue to apply to both arms on claim, replay and dispatch.

The primary key references one physical attempt. Resolve its scope through the attempt's node, run and namespace. A retry gets a separate attempt ID. The `attempt-trace/1` record holds availability, optional byte and item counts, masking and truncation flags, a UTC capture time and an optional SHA-256 digest for up to 256 KiB of retained evidence. The payload state records availability independently of masking and truncation. A bounded receipt binds the producing scope, dispatcher, sealed request digest, exact storage incarnation, raw byte counts, gaps and server-computed 8 KiB block hashes. Keep prompt, output and turn text in the artifact store. Reads verify each requested block against the receipt and check the storage identity and incarnation on local and versioned S3 reads. The migration creates no trace records for existing attempts and changes no published artifact.

When a command node publishes its output artifacts in [`publish_agent_records`](../src/kora/engine/agent_records.py), it inserts `artifact_lineage` rows in the same transaction linking the published `report` artifact version to each consumed upstream artifact version with `relation = "consumed"` and its declared `input_name`.

In a [two-agent chain](execution.md#sequential-personal-agents), the second agent publishes its `summary` and `session` in the same transaction as their lineage rows. Each row points to the exact version of the first agent’s `summary` and records `input_name = "draft"` and `relation = "consumed"`.

The pair of issuer and subject identifies one team owner with exact, case-sensitive comparisons. The issuer accepts 1–2048 visible ASCII bytes and the subject 1–255 ASCII bytes excluding NUL. Membership records carry the six independent grants per owner and namespace. Separate CLI and MCP tokens retain a unique digest, expiry and optional revocation time. Each graph account has a positive revision and a permissions document. A run binds to one graph and revision. Readers must verify that binding against the run and namespace. Unknown or incomplete schema evidence must never turn a bound run into a legacy run.

ADR-0031 reserves a controlled maintenance window for event positions. Use the next free ordinary revision after the deployed head when preparing that change. Before switching, verify the database and release, stop old writers and admission, prepare and validate positions, and keep incomplete work resumable. Reopen only with compatible writers and startup checks. An ordinary schema migration grants no installed execution authority.

Revision [`run_reviews_0045`](../src/kora/db/migrations/versions/0045_run_reviews.py) adds [run review records](../src/kora/db/run_reviews_v1.py) under the same upgrade leases and checks the attempt trace catalog first. Each entry binds a run and request key to a command digest, timestamps and a bounded JSON receipt. The earliest transcript or artifact deadline of the source runs controls visibility. Reads exclude expired rows immediately. A reservation first removes an expired row for the same run and key, then removes up to 32 other expired rows. Reviewed cases stay in Git. Stop previous writers before migrating. Downgrade requires a compatible backup.

Revision [`judge_preferences_0046`](../src/kora/db/migrations/versions/0046_judge_preferences.py) adds an empty [`judge_preference` table](../src/kora/db/judge_preferences_v1.py). Stop previous writers before upgrading. SQLite requires the ordinary upgrade lease and PostgreSQL requires the exclusive migration lease. Both verify the existing catalogs through `run_review` and refuse a conflicting table. Existing reviews stay intact. A previous judge call never enables future assessments. Restore a compatible backup to downgrade.

Each actor can save one current preference per published graph version. The primary key pairs `graph_version_id` with `actor_digest`. The foreign key to `graph_version.id` fixes the graph and namespace. A new version starts without a preference. The actor digest and the revision each use 64 lowercase hexadecimal characters. The [store](../src/kora/db/judge_preferences.py) creates a row only when absent and replaces it only when the supplied revision matches the current row. A conflict leaves the row unchanged.

The API validates the private JSON document containing the settings and question. Keep run data and instructions out of it. Store its UTF-8 bytes in a SQLite BLOB or PostgreSQL `bytea` so the 4,096-byte limit also holds for UTF-16 SQLite databases. Reading or saving a preference grants no permission to access evidence or execute a judge.

#### Team Git patches

Revision [`attempt_patches_0047`](../src/kora/db/migrations/versions/0047_attempt_patches.py) adds two empty [patch tables](../src/kora/db/attempt_patches_v1.py). Stop previous writers before upgrading. SQLite and PostgreSQL use the same leases as `0046`, check the catalogs through `judge_preference` and verify the new tables and indexes before advancing the revision. Restore a compatible backup to downgrade.

Each `attempt_patch` row belongs to one successful attempt. The publication transaction records the base Git revision (40 or 64 lowercase hex characters), byte count (0 through 8,388,608), SHA-256 digest and whether the server stored the bytes. The [store](../src/kora/db/attempt_patches.py) checks the run and namespace keys against the attempt's node and run. Reads use the `(run_id, attempt_id)` index and return up to 512 records in ascending attempt ID order. An extra record causes the read to fail.

The optional `attempt_patch_payload` row holds the bytes and a sequence of 32-byte SHA-256 hashes as SQLite BLOBs or PostgreSQL `bytea`. Each attempt has its own copy. The server verifies the whole digest before storing bytes. Each read selects one 196,608-byte page or the shorter final page and checks its hash. A stored empty patch has one empty page at offset zero. Removing the payload leaves the metadata intact.

The [Team server](../src/kora/standalone/team_server.py) checks its namespace at startup and every five seconds after a pass, including when new uploads are disabled. A read-only probe avoids writer admission when no row is due. The server defers a failed pass and waits for any active pass at shutdown. Read-time expiry remains independent of physical deletion.

For a finished run with a server copy, listing the patch and reading each page require a valid versioned retention policy. If the policy is missing or unreadable, these requests return HTTP 503 until it is restored. Active runs have no finish time yet. Runs from before patch storage keep their existing retention rules.

The `ix_attempt_patch_due` index orders checks within a namespace by `next_check_at`, then `attempt_id`. Each pass takes up to 16 due records and checks the run's frozen retention policy before deleting bytes. Unfinished runs and unreadable policies get another check after 30 seconds. For finished runs, the earlier transcript or artifact deadline applies. Two indefinite periods require no further checks.

#### Run repository revisions

Revision [`runtime_foundations_0048`](../src/kora/db/migrations/versions/0048_runtime_foundations.py) adds the empty [`run_repository_revision` table](../src/kora/db/run_revisions.py) on SQLite and PostgreSQL under the ordinary and exclusive migration leases. It checks all catalogs through `attempt_patch` before creating the table and verifies the new catalog before advancing the revision. Restore a compatible backup to downgrade.

Each row binds `(run_id, repo_name)` to the exact resolved full Git commit SHA (40 or 64 lowercase hex characters), requested ref (`requested_ref`), optional upstream mirror source (`source_ref`), and resolution timestamp (`resolved_at`). Resolution happens once per `(run_id, repo_name)` — at run start in Personal and at first attempt seal in Team — and stays pinned across retries, dependent steps, verification commands and publication even if the underlying branch moves later.

#### Personal SQLite backups and upgrades

On a personal Mac, [install the new release](../scripts/install_personal.sh) in a fresh application directory. Stop the service and back up the database and artifact store together. Protect the backup like the original private state. Upgrade in place with the original state directory, ownership and permissions intact.

**A file archive alone cannot guarantee recovery of saved results.** The [local store](../src/kora/plugins/storage/files.py) checks the canonical path, filesystem identity, device, owner and inode of `.kora-data/artifacts`. It also checks the [original inode of `artifacts/control.sqlite`](../src/kora/plugins/storage/state.py). Extracting a copy at the same path or replacing just that file with identical bytes can cause `API011` on a result read. A readable run list or inline preview does not verify the stored payload.

Startup refuses an older schema. From the directory containing `.kora-data`, use the new executable to upgrade the existing database explicitly. Keep the database URL relative so that URL decoding cannot change the path to the selected state directory.

```sh
test -f .kora-data/kora.db &&
    KORA_DATABASE_URL="sqlite+aiosqlite:///.kora-data/kora.db" /path/to/new/app/bin/kora db upgrade
```

After success, restart from that directory with the original credentials and HTTPS settings. Use `kora result run_ID --json` to verify a known, unexpired result and its usage. A cancelled upgrade from 0035, 0036, 0037, 0038, 0039 or 0040 can be retried after the writer has stopped.

For a downgrade, use only a compatible backup with a verified recovery procedure that preserves those identities. There is no supported way to rebind a copied store after disk loss. If the original files are lost or a restore fails the result check, stop the service, preserve the remaining state and backups, and escalate to the installation owner and Kora maintainers. Provide the release, schema revision, run ID and error code privately. Keep credentials and payloads out of the report. Do not edit the manifest, recreate the control file or bypass identity checks.

## Cost of one useful result

ADR-0010 records usage per attempt and model. Include discarded alternatives, failures, retries and superseded work. Preserve fresh input, cache reads, cache writes and output separately when supplied. Normalize counters that already include cache reads before adding them. For resumed sessions report the delta of whole-session counters. Record complete, partial or unavailable coverage. A missing observation remains unknown. Retain the known subtotal and label incomplete coverage. Keep subscription consumption distinct from token counts and API price estimates.

The [run cost reader](../src/kora/db/run_cost.py) joins all physical attempts in the selected run to their retained model rows in one read snapshot. A replacement report occupies the same attempt and model slot. The [API](../src/kora/api/run_cost_route.py) applies the existing [accounting rules](../src/kora/engine/approval_cost_totals.py) independently to the run, each step and each attempt. Add no live counters, result usage or approval snapshots. A later read can reflect a late report or a corrected estimate. Prices come from the saved estimates.

Read `token_totals` as five separate counts. Output already includes reasoning. An entry in `unknown_token_fields` marks a lower bound, including zero when nothing is known. Missing reports and coverage gaps make every run count a lower bound. An empty ledger has known zero cost. An attempt cancelled before claim is settled when it never started and has no lease history, worker, execution domain, usage rows, coverage report or pending recovery. A started agent without a report has unavailable coverage. A subscription alone is `not_billable` with no USD amount. With some priced rows and some missing, unpriced or subscription usage, `known_usd_estimate` is a subtotal and `usd_estimate` stays null. Coverage is independent of pricing. An unsettled execution with priced rows can have a numeric estimate and partial coverage. `observed_at` gives the oldest covered observation time and is null for an empty ledger or a missing report.

The [local Codex harness](../src/kora/plugins/harness/codex/usage_events.py) reports `completeness=partial` even when `observation_gap_attempts` and `attribution_gap_attempts` are zero. Zero means Kora detected no missing observations or attribution problems. The token snapshots from Codex cannot establish whether they cover all usage for the turn.

The [Pi CLI adapter](../src/kora/plugins/harness/pi/personal_stream.py) accumulates usage across personal tool calls and model responses. Team runs require one final assistant usage record. It checks that input, output, cache reads and cache writes add up to the reported total. Reasoning is part of output. Missing reasoning leaves partial coverage and an all-zero placeholder records a gap. The personal profile accepts subscription usage only and never reports an API price. The isolated team and local SDK profiles require API-key usage.

The [personal Claude Code reader](../src/kora/plugins/harness/claude/personal_stream.py) records one cumulative subscription row. Assistant messages contribute partial counts once per message ID. The terminal model total includes input, cache reads and writes, output and, when available, thinking tokens. The CLI list cost is informational. Subscription usage remains `not_billable` with no USD estimate.

The [Claude harness](../src/kora/plugins/harness/claude/usage.py) reads `output_tokens_details.thinking_tokens` on each call’s last `message_delta`. It counts these tokens as part of output. If the delta also supplies `reasoning_tokens`, both values must agree. A final per-model total keeps the reasoning count only when every call reported it and the per-call input, cache and output sums match the model total.

The [Claude adapter](../src/kora/plugins/harness/claude/run.py) stops reading at the first result. In the [post-result recording](../tests/plugins/harness/claude/recordings/constructed-usage-post-result-2.1.301.ndjson), a third call follows that result. The [current replay](../tests/plugins/harness/claude/test_usage.py) reports two calls and `complete` coverage. Late usage can therefore be missing even when Kora reports full coverage. [Issue #1704](https://github.com/realkarych/kora/issues/1704) tracks the outstanding requirement to retain that usage, mark coverage partial and keep shutdown bounded.

Personal deployments [reject USD budgets and budget headroom](../src/kora/ir/first_slice_configuration.py). Cost reads report observations and cannot stop spending. The design for soft dollar thresholds must account for reporting delay and the configured overshoot allowance. A disconnected worker can delay updates indefinitely. Mark the last known total as partial and show its observation time. Keep the namespace's accounting date in its configured time zone. When estimating daily usage, assign attempts to their start date. Distinguish budget warnings from enforceable time and event limits.

Snapshot the usage that was available at approval time and show its coverage. Later reports can improve totals without silently rewriting what the reviewer saw. Preserve the distinction between an empty history, a known zero, an unsettled execution and a provider that supplies no monetary rate. See [approval cost tests](../tests/engine/test_approval_cost.py).

For the [product pilot](README.md#does-kora-save-the-team-time), divide total human time in each group by its number of accepted results. Include graph setup, maintenance, review and corrections. If a group has zero accepted results, report that count and total effort without a ratio. Compare acceptance, regressions and spend under the same checks.

The [manual outcome pilot](../examples/outcomes/README.md) keeps a private worksheet outside Kora. Randomly assign 24 tasks within 12 matched pairs and retain the original assignment through retries and manual corrections. Count each task once when the independently verified final PR head merges within seven days. Link that head to the resulting commit through the PR even after squash. Track resolution and independently confirmed regressions over the next 14 days. Incomplete observation leaves quality uncertain. A correction adds effort without another acceptance. The offline report checks the worksheet against a supplied cutoff. It cannot authenticate Git or CI evidence or authorize publication.

## Personal publication and notifications

Revision [`personal_publication_0049`](../src/kora/db/migrations/versions/0049_personal_publication_and_inbox.py) adds four empty tables on SQLite and PostgreSQL. Earlier dry runs remain readable from resolved simulation waits.

- `personal_publication_action` binds a run and node to an attempt, reservation ID, destination, intent digest and receipt. A live reservation starts as `reserved`. Draft publication records `branch_published` before creation. A definitive response records `published`, `reconciled`, `reused`, `skipped` or `failed`. An `uncertain` action retains the lookup material. Only the receipt is exposed by action reads.
- `publication_dedup` reserves a key per namespace, graph and destination. The latest confirmed run, external identifier, URL, kind and observed head support a fresh remote check. An inconclusive write keeps its reservation.
- `personal_inbox_item` uses a ULID and enforces uniqueness on run, node and kind. The first acknowledgement records the timestamp. Later delivery updates preserve the read state.
- `personal_notification_delivery` tracks a channel and recipient per run and node. The confirmation transaction creates the queued rows and any inbox item together. A dispatcher records the attempt and retry deadline before leaving the transaction to check or post a comment. Settlement compares the attempt number and updates both receipts. A lost response can be reconciled from the marker without repeating publication.

At startup, recovery leaves an invalid reservation in place, emits `standalone.personal_recovery_skipped` and continues with later rows. If a database, validation, publisher or I/O error interrupts the notification loop, the outbox emits `standalone.personal_outbox_retry` and retries after one second. Consecutive failures double the delay up to 30 seconds. Worker dispatch continues and shutdown interrupts the delay. Both [warnings](../src/kora/standalone/personal_diagnostics.py) omit exception details and stored content.

Run `uv run --no-sync pytest tests/api/test_personal_publication.py -k 'outbox_retries or recovery_skips'` to check [retries, startup recovery and diagnostic privacy](../tests/api/test_personal_publication.py).

## Graph state and fan-out items

Migration 0050 adds three tables on SQLite and PostgreSQL. `graph_rotation_state` stores the next and last selected IDs, the last automatic run, count and timestamp by namespace and graph. `graph_state_entry` adds the state key and entry key to that scope. Keys are bounded to 64 and 256 characters respectively and the JSON value to 64 KiB. Each seen record retains the first committed run ID, item digest, artifact reference and timestamps across graph versions. By default a successful item commits its own entry even if the run later fails.

`fan_out_item` identifies an index from 0 to 63 within a run and collector node instance. It records input digest, child prefix, status, attempt count, optional error class, optional state identity and the successful artifact version. The normal attempt records remain authoritative for worker leases and recovery. [Deferred state](execution.md#rotation-and-bounded-fan-out) uses these existing item rows. For an accepted successful run, each successful stateful item that still lacks an entry supplies its saved digest and published artifact ID. The write uses the run finish time and preserves any prior entry for that namespace, graph, state key and entry key.
