# Trust and permissions

## Who can act on a result?

Give each step access to the resources it needs. In the [weekly report](../examples/weekly-report/graph.py), the agent gets read access to the exported messages. In the [flaky-test repair workflow](../README.md#what-a-graph-looks-like), publication requires separate access to the repository.

### Namespace roles

A namespace groups a team's graphs, runs and results. In the MVP, Kora signs the owner in automatically on a personal Mac. Teams use OpenID Connect (OIDC) for sign-in and assign roles within each namespace.

| Role | Responsibility |
| --- | --- |
| Viewer | Inspect graphs, runs and permitted results |
| Operator | Start and manage runs |
| Editor | Create graphs, publish versions and select the default |
| Admin | Manage access, secrets and limits on tools and resources |

Assign roles explicitly. A teammate who needs to inspect and start a graph needs both Viewer and Operator in its namespace. Editor and Admin grant neither role. Reading saved run inputs or output requires Viewer and `transcripts` in the same namespace. Grant approval rights separately. For example, an operator can start the SQL graph while a maintainer approves the resulting patch.

Only the installation owner controls [team graph protection](interfaces.md#stage-a-team-release-candidate). Keep the server environment, service definition and database outside the control of graphs, workers and namespace roles. Only that trusted startup path can change protection, name decision makers, pin the approved suite and rules or explicitly deactivate protection. An Admin cannot use a membership change to add a name. The server records `graph.protected` and `graph.unprotected` under the installation identity. Preserve the operator's change record separately.

Editor or Viewer can read trial metadata. Determine the enabled owner, current grants, credential validity and eligibility in the same snapshot as the history. Losing Editor or `transcripts` leaves a Viewer able to read the receipts. Each registration, including replay, requires a current Editor, a live credential or same-origin session, the matching protection revision and an enabled no-tools account. The selected team harness and the checked graph must agree on Codex or Pi. Bind protection to that selection so switching agents cannot reuse the old approval. Preserve the existing settings digest for Codex and prefix the encoded protection settings with `pi` and a zero byte for Pi. Check authority in the writer and expiry again before commit. Record `graph.candidate_registered` with the original owner and credential audit ID. Keep prompts, settings and OIDC names out of the event and status response.

The `decision_maker` status flag requires the named issuer and subject plus current Editor, Viewer and `transcripts` together. It indicates eligibility only. For [recorded evaluations](interfaces.md#evaluate-a-recorded-team-candidate), the server checks current grants and the configured issuer and subject for confirmation, rejection and release. It excludes the candidate author, original suite submitter and plan submitter by owner ID across all tokens and sessions. It rechecks the confirming identity before execution and release. Emergency rollback requires the named Editor and Viewer, the live revision, the exact previous active version and a reason. It remains available without transcript permission or a fresh evaluation. The team must establish that separate accounts represent independent people.

The [synthetic experiment](experiments.md) binds the independent maker and a distinct designated reviewer to the paired plan. The reviewer needs Viewer, transcripts and approve. The blind endpoint gives that reviewer only the first message, instructions and correction metadata. It denies series inspection and delivery by that identity. Ordinary run discovery and evidence surfaces exclude these assignments. Keep recorded worker authority on every claim, replay and dispatch, including when A is the active default. The server verifies the sealed report again in the release transaction.

Check the caller's access within the namespace on every lookup, even with an exact run ID. Check the operation and current ownership before accepting a change. A worker can report a result only for an attempt it currently owns. Its grant cannot stand in for a user's approval. Authenticate the caller before returning receipts or sensitive inputs.

The [authorization checks](../src/kora/engine/authorization.py) implement these role combinations. The API requests current authority when admitting publication, manual starts including receipt replay, event history and saved results. [Local test identities](../tests/api/test_namespace_authorization.py) exercise the team checks. The installed service still uses personal credentials.

The installed [static token provider](../src/kora/plugins/authentication/) retains the [personal grants and flags](../src/kora/protocols/authentication.py) from ADR-0011. A personal namespace grant permits publication, default version selection, manual starts and history reads. Run inputs and results also require `transcripts` in that namespace. Neither `approve` nor `platform` substitutes for a missing grant.

[Console login links](../src/kora/api/console_routes.py) work once and expire after 60 seconds. The bearer token stays with the CLI. The session retains the original access limits. Redemption requires exactly one of each navigation header with `Sec-Fetch-Site: none`, `Sec-Fetch-Mode: navigate` and `Sec-Fetch-Dest: document`. Reject any `Purpose` or `Sec-Purpose` header, including prefetch and prerender requests, before reserving the link.

Personal and team HTTPS links also require exactly one `Sec-Fetch-User: ?1`. Only personal loopback HTTP links may omit this header because Safari can omit it when macOS opens a URL. In that case Kora has no separate signal of user activation. If the header is present, reject duplicates and any value other than `?1`.

The [personal Mac console](interfaces.md#open-a-saved-run-on-a-personal-mac) permits HTTP only on `127.0.0.1` with an explicit port. Check the scheme and exact Host against the local socket, including its assigned port. Never derive the login link from client headers. This mode assumes a trusted personal machine. Cookies are shared across ports on the same host, so another local HTTP service on `127.0.0.1` could receive them. Keep the listener private and use HTTPS when local services are untrusted.

| Console | Session cookie | CSRF cookie | Attributes on both |
| --- | --- | --- | --- |
| Personal loopback HTTP | `kora_session` | `kora_csrf` | Host only, `Path=/`, `SameSite=Lax`, without `Secure` |
| Personal HTTPS and team OIDC | `__Host-kora_session` | `__Host-kora_csrf` | Host only, `Path=/`, `SameSite=Strict`, `Secure` |

Only the session cookie is `HttpOnly`. Reject duplicate values. Console API requests under `/console/api/v1/` require a same-origin session and reject `Authorization`. All console mutations, including logout, reject `Authorization` and require the exact Origin and an `X-CSRF-Token` header matching both the readable cookie and the session secret. Keep the content security policy and `Cache-Control: no-store` on both transports. Team sign-in and webhook delivery always require HTTPS.

Console responses set `Referrer-Policy: no-referrer`. Reads and navigation retain this policy. On personal loopback HTTP, personal HTTPS and team HTTPS, the browser client sets `strict-origin` only on same-origin POST and DELETE requests so WebKit sends the exact Origin. The referrer contains only the scheme, host and port, without the page path or query. The client blocks redirects. The server rejects a missing or `null` Origin on mutations.

A run link selects a page and grants no access by itself. Each result request rechecks the original credential, owner, namespace read grant and run membership. A Viewer can learn [why a run has no successful result](interfaces.md#errors-and-read-projections). Reading the output also requires `transcripts`. Event history alone does not authorize reading saved output. Logout, expiry or server restart ends the session. Result responses forbid caching.

Inspecting a graph version checks Viewer access and binds the requested version to the named graph and namespace. Its schema grants no access to values supplied to a run. Reading a retired release cannot activate it or make it the default.

For [run inputs](interfaces.md#inspect-run-inputs), check current namespace read access and run membership before checking transcript access. An inaccessible run stays indistinguishable from a missing run (404). A known run without transcript access returns 403 before any parameter read. In the same snapshot, verify the run's namespace, graph, pinned version and input storage binding. Read only the bounded parameter object. Exclude execution projections, secret bindings, worker credentials and request headers. Treat parameters as sensitive user content and keep them out of diagnostics. Supply secrets through the secret provider, never through graph parameters.

### Attempt trace access

Treat the entire [attempt trace](interfaces.md#inspect-an-attempt-trace) as result content, including the outline, availability, spans and validation diagnosis. Require `RESULT` on every page. The personal owner needs the namespace grant with `transcripts`. Team users need Viewer and `transcripts` together in that namespace. Event history, cost and published artifact metadata retain their existing `READ` checks.

Before any evidence lookup, authorize the run and verify that the attempt belongs to its node instance, that node to the run and the run to the namespace. Hide foreign identifiers and both blind experiment arms (A and B) with 404 (`API001`), even from the maker. Exclude both arms from trace capture. A visible run without result permission returns 403 (`API005`). After storage I/O, authenticate the live bearer token or Console session again and recheck the reader's identity and grants. Then read the scope, run completion time and frozen policy in a fresh database snapshot. Apply [both retention deadlines](data.md#attempt-evidence) before returning each page, including when the run finished during reauthentication. A cursor conveys no authority.

Treat a [worker attachment](attempt-trace.md#worker-handoff) as untrusted even on failure. Check registration, incarnation, domain, dispatcher, epoch, grant history, account, deadline, sealed request and closure before staging and again at settlement. Docker requires normal container closure against the pinned image. A no-runner proof cannot support a trace. Refuse capture on either blind arm at seal and ingest. Drop unsafe or unnegotiated evidence without changing the acceptance rules for the underlying outcome.

Validate cursor scope and signature before reading any blob. Verify each returned range against the committed digest index. Recheck the receipt in the fresh authorized snapshot before returning data. Masking covers known credential spellings and patterns across chunk boundaries. It cannot guarantee removal of every secret.

A `ValidationDiagnosis` uses a fixed stage (`input_selection`, `parse`, `schema`, `projection`, `policy` or `harness`) and a bounded allowlisted rule. Build `instance_path` as a JSON Pointer from declared field names and checked array indices. Stop before any unknown key. Limit `expected` to a safe type or constraint description and `actual` to a JSON type name. Omit enum and constant values, rejected values, worker messages and exception text. Use one-based line and column only for known JSON syntax positions. Leave unavailable details null.

Keep trace content, tool arguments, prompts, inputs, outputs and sensitive diagnoses out of public events and logs at every level. Render all returned text as untrusted data. A verified request establishes what Kora prepared. It cannot establish the provider's internal instructions or private reasoning.

### Schedule permissions

Viewing a [weekly schedule](interfaces.md#schedule-a-weekly-report) requires namespace read access. Personal mutations require both a namespace grant and `platform`. The default personal CLI credential has that flag. The default MCP credential can read schedules. Team mutations require Operator. Bearer authentication, namespace and graph checks apply on every request. Recheck the same identity and current grants after receiving the request body, before reading schedule details or validating inputs against a release.

A schedule stores the initiating owner and credential ID, never the bearer value. On each occurrence [recheck the current operator](../src/kora/engine/cron.py) under the writer locks. Personal starts require the same unexpired, unrevoked token and current grants. Team starts require the enabled owner and current Operator grant independently of the lifetime of the CLI or MCP token used at setup. Check the current worker, execution profile and enabled graph account before accepting a team start or overlap skip. Pausing remains available when the execution profile is down. A schedule has no secret override.

### Webhook permissions

Apply [schedule permissions](#schedule-permissions) to webhook management and the initiating identity. Each delivery, including a retry, needs a fresh signature and current authority. Under the start locks recheck the same binding revision, its pause state, permissions and team execution account. Check the time window again before commit. Only a new `set` changes who initiates future starts. A published graph cannot create a binding or choose its key.

Keep an independent random key of 24 to 64 bytes per binding. Provision it to the trusted sender and the API outside graph code. In the API directory (mode `0700`), create a regular file named `WEBHOOK_` followed by the returned binding ID, mode `0600`. The file contains `whsec_` followed by standard Base64 of the key, with an optional final newline. The [file reader](../src/kora/standalone/webhook_keys.py) requires the API user to own the file and directory. It refuses symbolic links, shared files and group or other access. Keep this directory outside workspaces and graph secret providers. Replace a key by atomically replacing the file. The API reads it for each delivery. During rotation the sender can sign with both keys.

The [delivery endpoint](interfaces.md#receive-a-local-webhook) rejects bearer credentials and cookies. Across all bindings one API admits up to four concurrent deliveries, capped by database read capacity. At saturation it returns 503 before reading the body. Hold the slot until the scoped key read and input preparation finish, even on cancellation. Signatures cover the ID, timestamp and exact body. The distinct key per binding prevents a signed message for one route from starting another graph. Keep keys, signatures, delivery IDs and raw bodies out of diagnostics. Possession of the key authorizes submissions for that binding only. It grants no read access to history or results.

### Team sign-in

The optional `team` extra supplies PyJWT and cryptography for the [OpenID Connect code exchange](../src/kora/plugins/authentication/oidc.py). The internal client uses configured HTTPS endpoints, a fixed redirect URI and an RSA public key for RS256. Each pending sign-in holds a single-use state, browser binding, nonce and PKCE verifier. A callback must match the browser that began the sign-in. The client uses S256 and checks the signed ID token against the issuer, client ID, nonce and validity interval. The [offline checks](../tests/plugins/authentication/test_oidc.py) use a local signing key and simulated provider responses.

Only the exact issuer and case-sensitive subject identify a team user. The issuer is an ASCII HTTPS URL of up to 2,048 bytes without a query or fragment. The subject contains 1 to 255 ASCII characters and excludes NUL. Login state expires after five minutes. The client clears expired entries when the next login begins and clears all pending entries on shutdown. Discard provider tokens after validation. Email and provider role claims confer no authority.

The internal [team credentials provider](../src/kora/plugins/authentication/team_credentials.py) requires a preconfigured, enabled owner for the issuer and subject. It issues distinct random Kora tokens for CLI and MCP and stores only SHA-256 digests of their values. Revocation affects the selected token. Each request reads the enabled owner and current memberships together. Refuse the entire request if the owner has more than 10,000 memberships. Kora tokens expire after eight hours. The caller cannot select a different lifetime.

The [team application](../src/kora/standalone/team_authentication.py) requires an explicit HTTPS origin and a callback URI on that origin. It has no worker routes and uses a separate credential provider from the personal service. The installation does not select this profile automatically. The [browser tests](../tests/team_authorization/test_team_browser.py) run the following operations with an offline provider.

| Operation | Access and effect |
| --- | --- |
| `GET /api/v1/auth/oidc/login` | Redirect to the configured provider. Bind the attempt to a secure, HTTP-only, SameSite=Lax cookie for five minutes. |
| `GET /api/v1/auth/oidc/callback` | Check the code, state and browser binding. Resolve the enabled owner and redirect to `/console/session` with a fresh session. |
| `POST /api/v1/auth/tokens` | Accept a JSON object with `purpose` set to `cli` or `mcp`. Return `token_id`, `purpose`, `expires_at` and the one-time value `token` with status 201. |
| `DELETE /api/v1/auth/tokens/{token_id}` | Revoke the current owner's matching token. Return 204 without disclosing whether the ID exists. |

Only a direct OIDC session can issue or revoke tokens. Both operations require the same origin, a matching CSRF header and cookie, and no bearer header. The responses forbid caching. Keep callback query strings out of access logs. Supply the CLI token through `KORA_TOKEN` and the MCP token through `KORA_MCP_TOKEN`. Neither client manages browser credentials.

An OIDC [console session](../src/kora/api/console_sessions.py) keeps the owner ID and a separate audit ID in server memory. Team sessions expire after 15 minutes without renewal. For a direct OIDC start, check the same live session during acceptance and receipt replay. Check the enabled owner and current Operator grant in the database transaction. Record the session audit ID in the event without issuing a bearer token. A session opened with a team CLI link still requires its original token. The [session page](../tests/api/test_team_sessions.py) shows only namespaces where the user has Viewer. Its transcripts flag reflects the current grant. A namespace approval grant never enables the global approval flag.

### Graph service accounts

Each graph has its own service account. A user, agent, schedule or webhook needs permission to start that graph. All four use the same account for execution. Starting a run grants the caller no direct access to the account or its secrets.

On a personal Mac, Kora sets up the account automatically. In a team namespace, an admin controls its permissions. A graph author can narrow those permissions for each step. The account cannot approve work on a person's behalf.

The internal [graph account checks](../src/kora/engine/graph_accounts.py) use the stable graph ID as the account ID. A team run and its account revision must be recorded together. Keep the initiating user in the run event. Leave earlier runs without a binding unchanged. Granting work or replaying an accepted start requires the bound revision to remain current and enabled. Re-enabling an account creates a new revision and cannot restore authority to an older run.

The initial permissions document permits only `{"version":1,"tools":[],"secrets":[]}`. Refuse execution unless the selected profile can enforce those restrictions. The team application refuses a trigger without a confirmed execution profile. It rechecks Operator in the transaction that accepts the start and Editor in the transaction that publishes a version or changes the default. Changing the default grants no read or execution access. Every start replay checks the current Operator grant. Recording or replaying an overlap skip requires a current, enabled account with supported permissions. A skip creates no run or binding. Kora [rechecks the execution profile](../tests/team_authorization/test_team_start_receipts.py) before returning a receipt. A revoked account never changes a previous event or the initiating user's identity.

[Worker claims](../src/kora/engine/attempt_claims.py) recheck the binding under the run lock and on both reads of a replayed receipt. An ordinary worker cannot receive a bound run. A team worker must match the confirmed runtime, worker, incarnation and execution domain. For both starts and grants, the [writer](../src/kora/db/transactions.py) checks the profile after any final PostgreSQL durability check, just before issuing the commit. Losing confirmation at this point rolls back the transaction. If confirmation is lost after commit, Kora withholds the receipt or assignment and preserves the committed history. Replay checks the profile again before delivery. Its profile refuses commands, secrets and additional agent capabilities. A team start checks the scheduler's existing policy limits before recording a run. These limits currently exclude nonempty tool rules and protected paths. Claim preparation adds a deny-all rule to the node policy and leaves existing restrictions in place. The [offline handoff](../tests/team_authorization/test_team_handoff.py) runs the scheduler and a synthetic worker without model access. [Receipt checks](../tests/team_authorization/test_account_claim.py) cover revocation between replay reads. The installed worker defaults to no confirmed team profile.

The current [service principal](../src/kora/protocols/authentication.py) identifies a worker. Its grant authorizes work on a specific attempt.

### Installed team execution

The internal [team service](../src/kora/standalone/team_service.py) composes the scheduler and a [single-slot worker](../src/kora/standalone/team_worker.py) with a separate private HTTP application. It rejects personal bootstrap state and static user tokens. The installation supplies dedicated team storage and a service credential scoped to one namespace, without transcripts, approvals or platform access. OIDC and team user tokens never go to the supervisor. The service checks the current credential, worker registration, incarnation and execution domain. The service initializes the empty default price revision before scheduler recovery. A PostgreSQL writer holds shared locks on the worker and its service credential until commit. A start acquires the capacity locks before locking the worker and its credential. Bound the wait for concurrent updates and recheck the current identity under the locks. A superseded registration cannot authorize a new run or recover its old profile by replaying registration.

Only a qualified supervisor for isolated Codex or Pi with a separate team API key may enable real execution. No installed command or environment setting selects one. Without that qualification keep starts closed. Never use the personal ChatGPT profile, its credentials or the personal exception for leader and process group evidence. The [recorded supervisor](../tests/team_authorization/test_team_worker.py) supplies no native evidence.

The internal [offline qualification](../src/kora/standalone/team_supervisor.py) on Apple silicon checks the private wheel inventory, interpreter and library using the existing release manifest. It runs a private digest-checked copy of Codex 0.179.0 or Pi 1.10.0. Pi uses a fresh model configuration with a single loopback provider. Recheck that configuration and empty authentication stores before dispatch. Bind the worker to the current group leader, a fresh incarnation and the device and inode of its private registry. A startup challenge requires a fresh process, authenticated loopback request, matching structured answer, observed usage and verified exit. Only the explicit test composition supplies a Responses peer. Its disposable credential has no external authority. The qualification ends with the worker.

For each turn, the [local runtime](../src/kora/plugins/runtime/local/team_codex.py) starts a detached process through the gate with a fresh home, empty workspace and explicit environment. Its macOS sandbox permits outbound TCP to the selected localhost port only. It grants no process creation or access to the user's home. Refuse system Codex configuration, personal authentication, unexpected provider settings, execution environments, MCP servers, extra instructions, tool activity and model rerouting. After native startup and before sending the prompt, [check](../src/kora/api/agent_execution.py) the sealed request digest, lease, grant, worker credential, registration and graph account again. Recheck the local binding before the write.

Record the first grant and gated process before activation. Confirm leader and group exit and require a complete empty environment-marker sweep before acknowledging closure. A local exit record alone cannot release control-plane capacity. Cancellation or refusal without a delivered closure leaves the attempt charged for recovery. Revocation during a completed turn prevents publication even when usage and closure can be recorded.

[Installed offline checks](verification.md#installed-team-agents-with-local-responses) use synthetic inputs only. The macOS sandbox profile is a qualification fixture for this path. Real use still requires owner authorization, independent verification of workload isolation and provider egress, a dedicated scoped team key with verified access and revocation, and live compatibility checks for the exact installation. Neither offline path grants this authority.

The first profile accepts one literal Codex or Pi node, one whole-object `$params` input, a summary schema and an agent session. It can end with an [Inbox review](#approving-the-actual-result). Config and parameters each have a 64 KiB limit. It excludes commands, graph secrets and additional namespace execution policy. Check the namespace policy before acceptance, attempt creation and the first grant. A change to an unsupported policy withholds the grant until the policy is compatible again.

For this team profile, the scheduler [cancels queued work](../tests/team_authorization/test_revoked_before_grant.py) only when it proves in one transaction that a newer graph account revision replaced the run's pinned revision and the sole attempt never received a grant. Re-enabling the account still leaves the old revision obsolete. Under the run lock, take the capacity locks, check the queued attempt and its original claim source revision, then pin the worker and its credential. Lock the graph against account changes and verify that no lease, execution, recovery or dispatcher history exists, including closed grants. Recheck the worker profile before commit. A run deadline takes precedence. A denied claim, missing or inconsistent evidence, an unavailable worker or a database failure leaves capacity charged.

Commit the cancellation of the attempt, node and run with their three scheduler events. Cancel the untouched pending review in the same transaction and record its node event when present. This frees the slot once. The next scheduling pass clears the mark after the usual cleanup checks. If the first grant wins the race, the existing execution and recovery rules apply.

The private API and worker reconstruct the same request and require a deny-all tool policy in both the config and effective policy. Recheck the pinned account before sealing the request and when accepting results. A revoked revision cannot publish an answer. A closed attempt can settle as failed with usage retained. Unconfirmed shutdown leaves capacity charged.

Read the saved pair only for a bound run in the worker's namespace. Check API-key billing on both session and usage records. Reading history after the worker stops requires the reader's current namespace grants. Access to the output still requires Viewer and `transcripts`.

### Decoupled team server and HTTP worker boundary

In `kora serve-team`, the server holds database credentials, S3 credentials (when configured), and the TLS private key. Startup refuses invalid or partial TLS, S3, OIDC, worker-binding, or `KORA_TEAM_INSTANCE_ADMIN` configuration, encrypted private keys, unmigrated databases, personal-authority databases, or unbootstrapped namespaces with bounded non-sensitive reason codes. Registered S3 and worker tokens are redacted through process diagnostics.

The mounted worker-agent routes (`seal` and `complete`) authenticate with `kind="service"` and `current_authority=True` through the server's service-token authenticator, independent of the user-facing OIDC/session authenticator. Every call binds to the single configured `TeamExecution` (`worker_id`, `incarnation_id`, `execution_domain_id`), checks `team.confirmed()` before initiating storage writes and before transaction commit, and checks the worker's service token and registration row on both read snapshots (`lock=False`) and writer transactions (`lock=True` with `lock_postgresql_worker_token` on PostgreSQL) without keeping plaintext worker tokens on the server.

`kora worker` enforces HTTPS-only origins, verified CA bundles, no proxies, and no redirects via `TeamHttpWorkerClient.from_environment(...)` and `KoraClient`. It refuses to start if `KORA_DATABASE_URL`, `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, or `AWS_SESSION_TOKEN` is present in its environment. On graceful shutdown or cancellation, `TeamHttpWorkerLoop` stops polling and never fabricates closure evidence or calls `complete` without verified closure evidence.

### Tools and isolation

Apply restrictions from the graph, preset and node together. A denial at any level takes precedence. For example, a graph cannot grant write access to a service the deployment makes read-only. Check tool arguments as well as tool names. If the harness or runtime cannot enforce a restriction, refuse the work.

Treat repository files, prompts, model output and tool requests as untrusted. The current deployment profile rejects `trust_repo_config: true` (ADR-0009).

Use the runtime to isolate workloads and the harness to enforce tool policy. The [shell filter](#shell-policy-input) remains in force while its role is reassessed.

The [Claude session](../src/kora/plugins/harness/claude/run.py) stops granting tool calls when it reads the first result or the message reader exits. The [policy bridge](../src/kora/plugins/harness/claude/policy.py) denies new callbacks and rechecks pending decisions before returning an allow. This check cannot revoke an allow already sent to the SDK.

### Secrets

Give each step only the secrets it needs, scoped to its operation and destination. Resolve them through the configured provider and retire them on exit. Keep secret values and fingerprints out of graph definitions, request identities, visible artifacts and logs.

### Checking results

Keep the evaluation criteria and check outside the agent's control. For checks in the target repository, revision verification covers only the declared protected paths. Assess the independence of the check separately. For the feedback report, verify message IDs against the original file. For SQL, an agent could change the query and the test that judges it. Run the agreed check from its verified revision against each patch. In the SQL example the row comparison must expose the 13 missing orders even if the agent reports success. The supervisor and control plane record the measured outcome separately from the agent's explanation.

The trusted supervisor controls process lifetime (ADR-0016). Run code and checks within the selected execution environment. Check the process group and storage owners before releasing authority. A separate local process alone cannot isolate hostile code.

## Approving the actual result

A graph author can insert a `human_input` step wherever a person needs to decide. Record the response with the exact inputs shown. For approval, show the result, supporting checks and action the person would authorize. In the SQL graph the maintainer approves opening a draft PR for the patch that scanned 72 GB and preserved every row. The usual merge process still applies.

Bind the approval to the bundle version, digests of the reviewed facts and, for a version-controlled change, the exact commit (ADR-0008). Show where each check came from, which protected inputs it used and what it left untested. The agent's explanation cannot certify its own result.

If the result or evidence changes, require a new review. Reject a response for different facts and keep the matching request pending. Ignore duplicate responses.

The [team Inbox](../src/kora/engine/inbox.py) asks whether to accept a saved agent result as the final result of this run. It requires Viewer, transcripts and approve together in the run namespace. Every operation checks the current user. A response also locks the run, verifies the enabled owner and current grants, checks the original token or live browser session and verifies the pinned graph account. The first committed answer closes the question. The run history records the reviewer and decision without copying the comments or output.

The version 1 form in `approval_request` identifies the waiting node, question, deadline, run, graph version and digest, producing step and attempt, summary and session versions and digests, output schema, source binding and cost snapshot. Its SHA-256 revision covers the complete serialized form. Store the reference to the summary in the node and request. Verify the saved artifacts using the result reader and compare their identities and the recorded cost again under the run lock. The version 1 response preserves this revision, the decision and any feedback. Expiry closes the wait without an actor or response.

The [recorded quote check](../src/kora/engine/quote_evidence.py) uses a version 3 form that also binds the report and command receipt versions, their contents and contracts, the literal prompt and the execution contract. Opening and answering a question require the original input, sealed request, saved result and session. Under the decision lock, reread the input and reconstruct the match, source references, consumed versions and branch selection. Reject changed or unavailable evidence and stale revisions. Expiry still closes the wait when a payload is unavailable.

This review attests only to the person's acceptance of that result. It confers no permission to publish, invoke an external action or approve a command. The [offline exercises](../tests/team_authorization/test_inbox.py) use a recorded supervisor. All installation and provider qualification gates still apply.

For [team commit reviews](architecture.md#opting-in-to-commit-reviews), only the server operator selects repositories. Protect the Git executables, repository directories, configuration and parent directories from candidates and reviewers. Use read-only mounts or equivalent permissions for the server account. A separate trusted process must maintain the authoritative local refs. Reuse a logical name only for the same repository across restarts. The reader checks the directory's device and inode before and after each lookup. It uses an isolated Git environment, file transport and an exact branch name under `refs/heads/`. It ignores URLs in review evidence. The reader has no secret resolver, credential binding, checkout, publication or code-host operations.

For each team lookup the [reader](../src/kora/plugins/vcs/git/remotes.py) gives Git and its upload helper a private configuration with a single `safe.directory` entry for the selected, pinned repository. This permits a read-only mount owned by another account. The file is removed with the temporary home after the read, including on failure or cancellation. No user or system settings change. Other Git providers receive no additional trust. Head reads use the resolved temporary directory for the working directory, home and hooks path, and stop repository discovery before its parent.

The [decision handler](../src/kora/api/bound_inbox.py) checks live reviewer access and the pinned graph account before reading Git outside database transactions. Under the run lock it checks the target again, reconstructs the v2 revision and checks the request, wait, context artifact, commit and gate digests. An explicit empty digest map represents a review without gates. Missing evidence, conflicting checks and invalid targets block decisions. The writer locks live grants and the graph account and guards expiry and session identity through commit. Both approval and rejection require a fresh head read. A missing reader, unknown repository or unavailable Git returns HTTP 503 (`API011`) for an otherwise current submission and leaves the wait pending. A changed or deleted branch invalidates the wait and returns HTTP 409 (`API006`). A replay cannot record a second decision.

The commit review list filters team runs by their current, enabled account binding before pagination. A superseded run contributes no item or cursor to a mixed queue. The service still checks the reviewer and each returned run in the same snapshot. If every matching run is inaccessible, the initial list request returns HTTP 403. A direct read or response for a superseded run also returns HTTP 403.

The head check is a point-in-time observation. It does not lock Git through database commit, poll continuously or grant permission to publish. The team server does not create these waits or run candidate code. The scheduler and dispatch checks below apply separately to compositions that enable them.

Commit-bound approvals store `bound_commit_sha`, `bound_digests` and `observed_head_sha` on `approval_request` and persist `pending_head` target and exponential backoff state in `wait.observation` JSON without modifying the database schema. The [scheduler sweep](../src/kora/db/pending_head_discovery.py) pages over open commit-bound waits and the [observer](../src/kora/scheduler/pending_head.py) guards physical `head_sha` calls with a bounded credit pool and per-tick budget, executing VCS reads strictly outside database transactions. Rows in backoff or closed states consume zero observation credits, and cancelled or stopped ticks drain in-flight tasks and release every credit. A moved branch durably invalidates the request with `status="invalidated"` and `error_class="candidate_moved"` (`reason="candidate_moved"`); a missing ref invalidates with `error_class="artifact_invalid"` (`reason="vcs_ref_missing"`); an unreachable remote persists exponential backoff for retry across restarts. The [CLI approval installation check](../src/kora/ir/cli_approval_installation.py) continues rejecting `config.binds` unless the installation explicitly sets `reads_heads=True` (for a `ReadsHeads` VCS provider) and validates the bound non-optional `VcsRef` input and any `gate_digests` references.

A commit-bound review must use the approval wait of the same node. The observation and the request must agree on the commit and all check digests. An oversized evidence field cannot stand in for an absent value. The scheduler rechecks the wait, node and digests after reading the branch head. An unversioned cost snapshot has no current estimate and must fit the same size limit as a versioned snapshot.

The version 2 revision covers the complete canonical `target_ref`, including the repository, branch, commit, base commit and diff evidence. A changed target at the same commit requires a fresh review. The resolved wait retains that target through restart. Before dispatching a draft, Kora reconstructs the reviewed facts and compares their revision with the saved version 2 answer. The dispatcher checks the revision again under the run lock after the remote head check. Legacy version 1 answers may omit the revision. If present, it must match. They still require consistent evidence and an unchanged revision throughout dispatch.

### Publishing a Git change

For a code-host approval, check the namespace's approver list when configured. Exclude the change author and every automation account used for this binding, including previous accounts, by stable host identity. Count a merge as approval only when `accept_merged_as_approval` is enabled. It defaults to false.

If the branch advances, invalidate the old request, fail the approval node and regenerate the evidence for the new commit. Check the approved commit again before starting downstream work.

Give the publication step the credentials it needs for the approved repository and destination. Keep publication credentials and signing keys away from the code under review (ADR-0023).

Opening a bound approval requires room within the 64 KiB observation limit for the complete target, the verification time and head SHA, and 1 KiB for the draft outcome. Pending retries can use that last 1 KiB because answering clears the retry state. The dispatcher rechecks that the outcome will fit before starting a new request.

An older wait can lack room for the verification time and head SHA. If adding them would exceed the limit, approval or rejection keeps the full target in the resolved wait and leaves both `last_observed_at` and `last_observed_head_sha` null. The approval request records the verified SHA and decision time. The same size limit still applies to dispatch.

Starting a draft requires an exact match between the saved target and the published `VcsRef`. An older approval without a target cannot authorize a create. For an earlier uncertain create, the saved intent digest still permits [historical lookup](interfaces.md#inspect-external-actions) for that same intent once the original call has finished.

The GitHub provider distinguishes a grant it rejected locally before sending a request from a possible lost reply. Kora records that refusal as `refused` with `precreate_unresolved`, `config_error`, the verified head and `create_attempted=false`. A corrected grant for the same intent can retry after fresh checks. Other refusals remain final. A protocol error code alone cannot establish that a create was never sent.

A request for review on the code host grants no approval (ADR-0025). Request reviewers only when the provider supports it and the recipient IDs are valid. With no named reviewers, leave routing to the host. Report delivery failures separately from the outcome of the work.

## Threat scenarios and controls

| ID | Affected boundary | Required result |
| --- | --- | --- |
| TM-01 | Identity and namespace | Reject cross-namespace access, confused principal types and obsolete worker grants |
| TM-02 | Webhooks and browser sessions | Authenticate deliveries, constrain replay and require the intended browser origin for mutations |
| TM-03 | Tools, checkout and protected checks | Apply the effective policy and verify the protected source before trusting a check |
| TM-04 | Graph parsing and evaluation | Treat documents as bounded data. Constrain schemas, references, templates, expression cost and output |
| TM-05 | Candidate and supervisor | Keep lifecycle and publication authority separate. Verify process termination and the actual checkout |
| TM-06 | Secrets and outbound calls | Limit destinations, credentials, payloads and redirect behavior to the selected integration |
| TM-07 | Transcripts, projections and UI | Authorize each content read, render untrusted content safely and keep it out of diagnostic fields |
| TM-08 | Evidence and reviewer | Bind approval to independently collected facts and the current revision |
| TM-09 | Delayed work and recovery | Check the grant, deadline, observation identity and execution status before applying late results |
| TM-10 | Capacity and release | Bound queue, expansion, concurrent reads, temporary storage and retained work. Account until release is verified |
| TM-11 | Storage identity | Bind named content to the exact store, immutable version and owner. Refuse alias substitution and changed replay |
| TM-12 | Supply chain, installation and CI | Use trusted check selection, pinned inputs and verified distribution identity. Do not execute proposed agent instructions as review authority |

### Shell policy input

The [policy test](../tests/plugins/policy/test_tool_policy_layers.py) reads the following canonical set of first words. The [policy provider](../src/kora/plugins/policy/) must apply the same restrictions even when a shell request is allowed in general.

- a first word whose case-folded basename is a shell (`sh`, `bash`, `zsh`, `dash`, `ksh`, `fish`, `csh`, `tcsh`, `ash`, `mksh`, with an optional `r` prefix and version suffix, such as `rbash` or `zsh-5.9`), a builtin that evaluates an argument such as an array subscript (`let`, `declare`, `typeset`, `local`, `export`, `readonly`, `read`, `printf`, `print`, `unset`, `test`, `[`, `mapfile`, `readarray`, `wait`, `getopts`, `integer`, `float`, `vared`, `exit`, `return`, `shift`, `break`, `continue`, `logout`, `bye`, `compgen`, `complete`, `ulimit`, `jobs`), a wrapper or launcher (`env`, `xargs`, `eval`, `exec`, `source`, `.`, `command`, `builtin`, `sudo`, `doas`, `nohup`, `timeout`, `nice`, `time`, `stdbuf`, `setsid`, `busybox`, `awk` with an optional `g`, `m` or `n` prefix, `osascript`, `uv`, `uvx`, `npx`, `bunx`, `pnpm`, `poetry`, `watch`, `caffeinate`, `arch`, `script`, `flock`, `chroot`, `ionice`, `taskset`, `chrt`, `unbuffer`, `parallel`, `su`, `runuser`, `strace`, `ltrace`, `gdb`, `ssh`, `tmux`, `screen`, `nix-shell`), `apply_patch` or `applypatch`, a reserved word or modifier (`!`, `coproc`, `trap`, `noglob`, `nocorrect`, `if`, `while`, `until`, `for`, `case`, `select`, `function`, `then`, `do`, `[[`, `repeat`, `foreach`), or starts with `python`, `pypy`, `perl`, `ruby`, `node`, `bun`, `deno`, `php`, `lua`, `tclsh` or `pwsh`.

### Local command shutdown

On macOS, other commands starting or exiting during a [scoped Bash stop](../src/kora/plugins/runtime/local/command_stop.py) can change the user process list between reads. If a read is unstable or the two lists differ, and the runner holds no members and has seen no group ambiguity, it repeats the full check on the next poll. The initial sweep and the [final confirmation](../src/kora/plugins/runtime/local/scoped_shell.py) share the original deadline. Incomplete evidence at the deadline keeps the shell slot occupied.

On macOS the user process list can still include an exited process awaiting collection by its parent. When a live lookup misses, the [local runner](../src/kora/runner/identity.py) can account for that entry only if the kernel reports a zombie outside the command group with the same unique identity recorded before launch. It checks that evidence again after the matching empty-group inventory. A PID alone cannot satisfy the check. Group members, tracked processes and uncertain identities still require resolution. This evidence never authorizes a signal.

### Installed execution

Verify the selected installation, native artifacts and actual inputs of the running process. An archive digest alone cannot establish which files or database the process opened. The trusted generation, live worker binding and committed grant must agree before execution. A copied fixture or an isolated registration check does not qualify the private Mac installation. Use [installation checks](../src/kora/standalone/agent_installation.py), the [private worker channel](../src/kora/standalone/private_worker_unix.py) and [SQLite binding](../src/kora/sqlite/) for the exact platform rules.

The [personal Mac service](../src/kora/standalone/personal_service.py) is an explicit local exception for an owner using ChatGPT on Apple silicon. Use a [verified package](releases.md) or install from a trusted checkout into a new private prefix. Startup checks the installed files against the wheel manifest and interpreter pins, checks the selected native release digest and locks the state directory. Only the embedded worker receives a rotating Kora service credential. Only the pinned Codex process receives the location of the operator's default profile. User instructions there may affect answers. The graph cannot choose a profile, tools, MCP servers, working files or credentials.

Only `install-agent` fetches the optional personal binary. The [installer](../src/kora/cli/install_agent.py) requests a fixed public GitHub release without credentials or environment proxies. It permits one HTTPS redirect to the GitHub release asset host and enforces size, time and SHA-256 limits. It reads just the selected regular member from the verified archive, checks the executable pin and links it into a private version directory without replacing an existing path. Sign-in remains a separate user action. `update` reads the public release redirect and prints package-manager instructions. Neither mechanism runs downloaded code.

For [personal Pi](verification.md#pi-with-a-chatgpt-subscription), the pinned CLI runs with a fresh home and working directory. Its private agent directory links only the current user's private regular `~/.pi/agent/auth.json` file. Pi owns OAuth login and refresh. Kora does not copy or parse its contents. The trusted CLI can access that file, including other provider entries it contains. The personal profile assumes a trusted local user and binary. Disable sessions, extensions, tools, skills, project instructions, templates, themes and MCP. Pass the output schema and prompt on stdin. Accept one completed `openai-codex` answer, reject tool activity, retries and model changes, and validate the object against the graph schema. No personal credential or profile is mounted in team execution.

The only command in this mode runs the [installed report module](../src/kora/standalone/feedback_report.py). The worker checks the script digest and passes the verified bytes to the isolated interpreter. The child receives its inputs on stdin in a private directory with an empty environment. It has no tools or child processes. The graph cannot supply executable bytes, paths or extra arguments.

For an ephemeral Codex or Pi session and the checked report process the local registry records the grant, process and closure. After shutdown the worker attests to the leader and process group only. This cannot detect a descendant that detached from the group. Kora does not inspect other processes' environments in this mode. A proven failure before launch can close a failed attempt. Unconfirmed shutdown keeps capacity charged. Other runtimes retain their existing evidence requirements.

For Docker workers, the Engine Unix socket and host cgroup v2 hierarchy remain strictly inside the supervisor boundary and are never exposed to candidate containers. Candidate containers run hardened: unprivileged user, `NetworkMode: none`, private PID and IPC namespaces, non-privileged, read-only root filesystem, `CapDrop: ["ALL"]` with no added capabilities (accepting Engine API 1.45 `null` or `[]` for `CapAdd` and `Binds` while refusing omitted or non-empty values), no host bind mounts, `no-new-privileges`, `RestartPolicy: no`, and bounded PID, memory, and log limits. [`DockerRuntime`](../src/kora/plugins/runtime/docker/runtime.py) records its binding in the host-side atomic fsync JSON+`flock` [`BindingRegistry`](../src/kora/plugins/runtime/docker/registry.py), keeps `attempt_dispatcher` as control-plane authority, accepts immutable `sha256:` digests in both top-level `Image` and `Config.Image`, and deletes the container and unique `/work` volume only after verified `container+cgroup_v2` termination evidence is durably persisted. `runtime="docker"` never inherits the personal `leader_group` exception or any host-PID scope, and non-Docker runtimes cannot submit `container+cgroup_v2`.

The [attached Docker profile](../src/kora/plugins/runtime/docker/profile.py) relies on an operator-qualified image and entrypoint for the pinned binaries, fresh configuration and isolated loopback provider. A digest authenticates the selected bytes. It cannot establish that a binary is trustworthy or that a provider performed inference. The Linux check uses one disposable loopback token per candidate, no live provider credentials, no tools and no external network. The worker token, database, artifact store, registry and Engine socket stay on the trusted side.

The [Engine transport](../src/kora/plugins/runtime/docker/attach.py) bounds the upgrade header, frame count and output sizes. It keeps stdout and stderr separate and disables daemon logging. Raw streams remain private to the supervisor. Session observation and bounded log reads require verified termination and end at release. A candidate cannot supply a serialized Kora session, usage report or closure record.

The separate [workspace transfer](../src/kora/plugins/runtime/docker/transfer.py) accepts only `request.json`, `result.json`, `stdout` and `stderr` directly under `/work`. It checks the directory archive as bytes without extracting paths. It refuses links, aliases, duplicates, alternate headers, unexpected ownership and modes, and malformed or oversized archives. The request must match the sealed digest before launch and after termination. Reads compare every file against the first verified snapshot. The archive and attached session modes are mutually exclusive. File outputs remain untrusted and grant no publication authority.

### Diagnostics

The team credentials provider emits `authentication.team.outcome` at DEBUG with the operation and a bounded outcome. Login identifiers, token values and digests stay out of the event. The [OIDC tests](../tests/plugins/authentication/test_oidc.py) and [session tests](../tests/api/test_team_sessions.py) run with `uv run --no-sync pytest tests/plugins/authentication/test_oidc.py tests/api/test_team_sessions.py`.

[Issue #91](https://github.com/realkarych/kora/issues/91) owns unassigned rows of the [component activation inventory](https://github.com/realkarych/kora/blob/1b5483f73145fff73cd55ca650e1f77c3555a534/knowledge/specs/observability.md#7-component-coverage-and-activation). The implementing change owns its component’s row and adds one for a new component. Record the event catalog, safe fields, commands and named tests. Ship diagnostics and their evidence with the component.

Operational logs, durable events and retained payloads have separate owners. Use [structured diagnostics](../src/kora/observability/) with safe, bounded event names, levels, codes and verified correlation fields. Keep raw prompts, tool arguments, transcript text, credentials, local paths and arbitrary exception details out of logs. DEBUG has the same content limits. Redaction of known secrets alone cannot make arbitrary user content safe.

Bound queues and writes, account for drops and preserve the ability to stop the sink. Diagnostic failure must not block scheduling, confer authority or change the result of an operation. Loggers belong to their component. Entry points own configuration. Keep CLI and MCP stdout usable by their clients. Test failure behavior at the actual process or runtime boundary before claiming isolation.
