# Interfaces

## One operation, several clients

ADR-0002 puts every public management operation, including administration, in the HTTP API under `/api/v1`. Each operation has a CLI command and an MCP tool. The [Python client](../src/kora/client/) carries requests for the [CLI](../src/kora/cli/) and [MCP tools](../src/kora/mcp/). The web client uses the API's OpenAPI model. Keep validation, permissions, state transitions and retry semantics consistent. A CLI preflight can improve an error message. Only the service can authorize a mutation.

The [Python transport](../src/kora/client/network.py) reuses a pooled TCP connection for up to four seconds after reading the previous response. This leaves a margin before the server's five-second keep-alive cutoff. Opening a fresh connection uses the same request deadline. If the connection breaks after sending, the outcome remains unknown and the transport never replays the request.

The authoring machine owns local paths. Compile a graph there, then submit its serialized definition. A remote service must not interpret a client path as a server path. Stdio tools may have local capabilities that an HTTP-mounted tool cannot have.

For personal use, `kora up` starts or reuses a private loopback service. `kora down` stops it and preserves the database and credentials. `kora run graph.py` compiles the graph locally, deploys it, starts that exact version and waits for the saved result. The service checks each `/api/v1` request under the caller's credentials.

The [installation commands](releases.md) run on the client. On macOS and Linux, `kora setup` starts or reuses a personal service on a free port by default. `kora doctor --personal` checks the platform, service dependencies, executable and service without launching an agent. Both setup and doctor reject empty executable files. A successful service check verifies the local Kora API connection. Check the agent subscription separately with its own client. Use `--state-dir` or `KORA_STATE_DIR` for separate private state. With no remote settings and the default namespace, `runs`, `result`, `deploy` and `open` can use the default personal directory. An incomplete remote configuration must never send a request to a personal service.

`kora demo` previews four synthetic inputs offline. After validating local settings and arguments, `kora demo --run` starts or reuses the private service, then deploys and starts the bundled feedback graph using the active personal harness. It uses the standard graph and result API, waits for the saved result and defaults to idempotency key `kora-demo-feedback-v1`. A fresh `--idempotency-key` requests new work. The same default-version and subscription rules apply as for `run`.

For a new service, `setup`, `up` and `demo --run` search `PATH` for Codex, [Claude Code](verification.md#personal-claude-code) and [Pi](verification.md#pi-with-a-chatgpt-subscription), in order, then try the optional installer locations. Use `--codex PATH`, `--claude [PATH]` or `--pi [PATH]` to choose an executable. `KORA_PERSONAL_CODEX`, `KORA_PERSONAL_CLAUDE` and `KORA_PERSONAL_PI` also select an executable, including for manual `kora api`. A single CLI selector sets the primary harness for demos and optional judging. Several executable variables can coexist. The service discovers the remaining clients at startup and routes each agent to its declared harness. Preflight and deployment report IR018 for each unavailable client. Without a CLI selector, `setup`, `up`, `doctor --personal` and `demo --run` follow the running service’s primary harness even when several executable variables are set. Stop the service before switching or use a separate state directory. `kora demo --run --claude` requests Claude Code. Graph deployment, triggers, results, cancellation and cost use the same HTTP, CLI and MCP operations for all three harnesses.

For manual `kora api`, every configured executable path must be absolute. The first configured client in Codex, Claude Code, Pi order becomes primary.

For team HTTP deployments, `KORA_TEAM_WORKER_HARNESS` selects `codex` (default), `pi` or `claude` on the local or Docker runtime. Alone it selects the graph profile for authoring without a worker. Execution still requires a matching runtime, worker, incarnation and execution domain. This setting cannot qualify a supervisor or authorize live provider access. See [installed team execution](trust.md#installed-team-execution).

### Trusted project registration

Set `KORA_REPOSITORIES` before starting a personal service. The fallback is `KORA_PERSONAL_CODING`. Supply one trusted checkout path or up to 32 paths separated by commas or colons. Each canonical directory name becomes a unique project name. Startup pins its current Git HEAD commit and disables native MCP. Kora places worktrees under `$KORA_STATE_DIR/worktrees/<project>`. The graph must still name that project and commit. Restart after advancing HEAD to register a new revision.

For explicit aliases, revisions, live refs, command profiles or MCP permission, supply a strict JSON object mapping each project name to `path` (absolute canonical Git root), `rev` (full commit ID) and/or `refs` (explicit allowlisted branch/ref names such as `HEAD`, `master` or `origin/HEAD`), optional `upstream` (`true` for `origin` or `{"remote": "..."}` via a Kora-managed bare mirror under `$KORA_STATE_DIR/mirrors/`), optional `commands` (named `{argv, max_timeout_seconds}` profiles, or `true` in Personal for static literal `cmd`), and optional `mcp` (boolean, default false). Personal path registration also permits `HEAD`. Each run resolves and pins one full commit SHA per repository in `run_repository_revision` (at run promotion in Personal and at first worker seal in Team) so retries, downstream `VcsRef` handoffs and checks stay on that exact commit. Both Personal forms store worktrees and patches under the state directory by default (the working directory for manual service startup). Set `KORA_WORKTREES_DIR` to override the root with a trusted absolute path, and use `POST /api/v1/worktrees/prune` (`kora worktrees prune` / `kora_prune_worktrees`) or optional `KORA_WORKTREE_TTL_SECONDS` to clean finished Kora-owned worktrees safely. Team retains `~/src/worktrees/<checkout-name>`. Both forms have a 64 KiB limit. The worktree parent must be outside the checkout and pass directory checks at registration and before use. See the [walkthrough](../docs/src/content/docs/coding.md). Team registration always requires JSON.

Apply the [project name rules](graph.md#work-on-a-trusted-project) to the directory name for path registration or the key for JSON registration. To register a directory with spaces, use a JSON alias and reference it in `repo`. The patch directory still uses the checkout name. Two JSON aliases may point at the same checkout with different full commits. Each alias has its own revision and MCP grant. A request must satisfy all three fields of one grant. Personal startup distinguishes an invalid project name, a bad checkout path and an unsafe worktree root in its hints without printing supplied values. These failures retain `API003` and exit status 78.

The service checks each [pinned workspace](graph.md#work-on-a-trusted-project) against the startup map at publication, launch and admission. Normal deployment and trigger permissions apply, including for Kora MCP clients. The Console, `kora trigger`, schedules and signed webhooks all use the same checks. `kora run` pins the deployed release. Use `--graph-version` to select an explicit release with `kora trigger`. For [local Team execution](#team-server-and-decoupled-worker), provision the same project pins on the server and the worker. Recorded evaluations and Docker execution receive no project grant. Native MCP inside an agent requires a separate [owner grant](trust.md#trusted-personal-coding) and `mcp=True` on that node.

Agent output, usage, cancellation and event reads retain their existing contracts. The attempt ID identifies the [local worktree](execution.md#personal-coding-attempts). The help for `run`, `result` and `artifacts` explains how to locate a Git patch from the successful coding attempt ID. With `att_ID`, look for `kora-ID.patch` beside the worker's worktree. No checkout paths, patch bytes or shell transcripts are added to HTTP results. Like any structured answer, the model's output can contain project data.

## Operating Kora through an agent

For the MVP, an authorized agent can take the [weekly report](../examples/weekly-report/graph.py) from source to a scheduled run through the CLI or MCP. It writes and compiles the graph locally, publishes a version, runs it on last week's messages and checks the report. If the counts are wrong, it inspects the inputs and results, fixes the graph and tests a new version before scheduling it.

Send MCP tool calls as UTF-8 JSON with unique keys in every object. The authoring and operating servers [refuse ambiguous input locally](../tests/mcp/test_stdio_input.py) before acting on a tool call. Correct the input and send another request on the same connection.

The API checks the user's authorized agent session on each request. Inside a graph, agent nodes receive typed inputs and their configured tools. They have no access to Kora's management API, MCP server or operator credentials. The [graph service account](trust.md#graph-service-accounts) governs the work inside each run. A step that requires a person's decision still waits for that person.

The current [CLI](../src/kora/cli/) and [MCP tools](../src/kora/mcp/) cover compilation, version registration and selection, graph discovery, manual starts, [weekly schedules](#schedule-a-weekly-report), [webhook bindings](#receive-a-local-webhook), [run discovery](#find-runs), run events, [attempt traces](#inspect-an-attempt-trace), [run inputs](#inspect-run-inputs), [run cancellation](#cancel-a-run), costs, saved results, [saved output comparisons](#compare-saved-outputs), [external action status](#inspect-external-actions), [artifact metadata and lineage](#inspect-artifacts-and-lineage) and [team Inbox decisions](#review-a-team-result). Full administration remains an MVP target.

## Trace a request

Use the [route declarations](../src/kora/api/routes.py) and the registered application as the inventory for a given build. A route in the source can still be unavailable in a particular installation.

The authenticated `/api/v1/openapi.json` describes bearer-protected operations with `BearerAuth`. Operating MCP lists optional tools without contacting the service. If a tool returns `API001`, check whether the installation exposes the corresponding route before looking for the requested resource. The health probe and signed webhook delivery use no bearer credential. When enabled, the current-session operation also accepts the console session cookie. HTTP 422 responses use `ApiErrorEnvelope` with a top-level `error` object.

| Intent | Boundary | Behavior to preserve |
| --- | --- | --- |
| Probe the service | `/healthz` | Report service health without exposing protected data |
| Inspect the schema | `/api/v1/openapi.json` | Respect the installation's access policy |
| Register a graph version | `/api/v1/namespaces/{ns}/graphs/{graph}/versions` | Validate, freeze and identify the accepted version |
| Select a default | `PUT /api/v1/namespaces/{ns}/graphs/{graph}/default-version` | Check the expected current ID and switch future unpinned starts to an active release |
| Find graphs | `GET /api/v1/namespaces/{ns}/launchable-graphs` | List the active default version of each compatible graph in name order |
| Inspect a release | `GET /api/v1/namespaces/{ns}/launchable-graphs/{graph}` | Return the default or requested version, its number and its parameter schema |
| Inspect the graph | `GET /api/v1/namespaces/{ns}/launchable-graphs/{graph}/topology?graph_version=gv_ID` | Read the nodes and edges of one release |
| Start one run | `POST /api/v1/namespaces/{ns}/graphs/{graph}/runs` | Send `{"params": ...}` with an optional `graph_version` in the body and an optional `Idempotency-Key` header. Resolve an authorized version and record the start receipt. |
| Find runs | `GET /api/v1/namespaces/{ns}/runs` | List runs across releases in descending creation time and run ID order |
| Follow history | `/api/v1/namespaces/{ns}/runs/{run}/events` | Return only authorized, ordered and bounded events |
| Preview cancellation | `GET /api/v1/namespaces/{ns}/runs/{run}/cancel-preview` | Return exact impact counts, a page of IDs and the revision to confirm |
| Resolve interrupted work | `POST /api/v1/namespaces/{ns}/runs/{run}/resolve` | Verify process exit and apply an Operator decision to one Personal attempt |
| Send a wait event | `POST /api/v1/namespaces/{ns}/runs/{run}/signal` | Verify the subscription and payload for an existing Personal run |
| Cancel a run | `POST /api/v1/namespaces/{ns}/runs/{run}/cancel` | Recheck authority and revision under the run lock and report outstanding work |
| Inspect an attempt | `GET /api/v1/namespaces/{ns}/runs/{run}/attempts/{attempt}/trace` | Require result access for the outline and every section |
| Inspect run inputs | `GET /api/v1/namespaces/{ns}/runs/{run}/inputs` | Require current read and transcript access before previewing saved parameters |
| Read a saved result | `GET /api/v1/namespaces/{ns}/runs/{run}/result` | Require a personal token with the namespace's current `transcripts` grant |
| Compare saved outputs | `POST /api/v1/namespaces/{ns}/graphs/{graph}/evals/compare` | Check explicit run pairs against expected JSON with current read and transcript access |
| Inspect external actions | `GET /api/v1/namespaces/{ns}/runs/{run}/actions` | Read recorded draft and service publication outcomes |
| List run artifacts | `GET /api/v1/namespaces/{ns}/runs/{run}/artifacts` | Page through published artifact summaries in ID order with current read access |
| Inspect an artifact | `GET /api/v1/namespaces/{ns}/artifacts/{art}` | Return metadata and, only with result access, a bounded JSON preview |
| Traverse lineage | `GET /api/v1/namespaces/{ns}/artifacts/{art}/lineage` | Page through upstream or downstream edges between published artifacts in the same namespace |
| List questions | `GET /api/v1/namespaces/{ns}/inbox` | Page through pending questions for this reviewer |
| Inspect evidence | `GET /api/v1/namespaces/{ns}/inbox/{item}` | Return the bound result, cost snapshot and revision |
| Respond | `POST /api/v1/namespaces/{ns}/inbox/{item}/respond` | Accept one answer for that revision before expiry |
| Inspect the signed-in session | `/api/v1/auth/current-session` | Return access state for the current principal |
| Operate a worker | Worker registration, claims, grants, heartbeats and usage | Recheck the worker and the exact scope of each operation |

### Discover accessible namespaces

Before selecting a namespace, run `kora session --json`, call operating MCP `kora_session` or use `await client.get_current_session()`. None needs an initial namespace. These clients use a user bearer token with `GET /api/v1/auth/current-session`. The console uses its same-origin session. Worker credentials cannot discover user access.

The [session page](../tests/api/test_session_parity.py) lists up to 100 readable namespaces with a `transcripts` flag for each. The team list requires Viewer access. An empty list means the signed-in user has no readable namespace. Continue with `next_cursor` as CLI `--cursor`, MCP or Python `cursor`, or the HTTP query parameter `cursor`. Each page checks current grants and binds the cursor to that credential or browser session. Use `kora session` for a readable list.

### Manage team access tokens

The [Access tokens panel](console.md#managing-team-access-tokens) uses the following browser authentication operations. Each requires a live, direct OIDC session on the configured HTTPS origin and rejects an `Authorization` header. A session opened through a CLI link cannot manage credentials. Responses carry `Cache-Control: no-store`.

| Operation | Request and result |
| --- | --- |
| `GET /api/v1/auth/tokens` | Send an empty body. The response contains `items` and `next_cursor`. Each item contains only `token_id`, `purpose`, `created_at` and `expires_at`. |
| `POST /api/v1/auth/tokens` | Send JSON with only `purpose` set to `cli` or `mcp`. HTTP 201 returns `token_id`, `purpose`, `expires_at` and the one-time `token` value. Its lifetime is eight hours. |
| `DELETE /api/v1/auth/tokens/{token_id}` | Revoke the matching token owned by the signed-in user. HTTP 204 also covers absent, foreign and previously revoked IDs. |

The [list](../tests/team_authorization/test_access_tokens.py) returns up to 100 unexpired, unrevoked tokens for the current owner in descending token ID order. When more remain, `next_cursor` holds the last ID on the page. Use `?cursor=ID` to continue. Each page rechecks access and selects IDs strictly below that value. A null cursor ends the list. Unknown or repeated parameters and malformed cursors return HTTP 422. The query never selects token values or digests.

All three requests require `Sec-Fetch-Site: same-origin`. If present, `Origin` must match the console. POST and DELETE require it and a matching `X-CSRF-Token` header, `__Host-kora_csrf` cookie and session secret. Supply a CLI token through `KORA_TOKEN` or an MCP token through `KORA_MCP_TOKEN`. Neither client manages browser credentials.

### Check a graph before publication

Run `kora preflight graph.py --json` against the intended installation. The CLI compiles Python locally. The authoring MCP tool `kora_preflight` takes a `path` to compiled JSON or YAML. Both use `KoraClient.preflight` and `POST /api/v1/namespaces/{ns}/graphs/{graph}/preflight`. Send the same `graph`, `ir` and empty `resources` as a deployment, up to 4 MiB. Publication access (Editor on Team) is required even for a new graph. Callers cannot specify an executor or override permissions.

A completed assessment returns HTTP 200 and the digest of the submitted IR. Read these fields independently.

- `installation.valid` reports compatibility. Read errors, warnings and their omitted counts under `installation`. A profile mismatch is a completed assessment and can stop preparation before later checks run. Invalid requests and authoring errors use the existing deployment errors.
- `operator` reports the caller's start permission. The graph account can be `enabled`, `unavailable`, `requires_publication` for a new team graph or `not_required` outside Team.
- `executor` describes current evidence. A configured worker can be inactive, unavailable or registered only. A recorded worker proves only the recorded path. Personal execution remains unverified. No result attests to provider access, capacity or successful execution.

Preflight and deploy return HTTP 422 (`API003`) if the submitted graph exceeds the [output inventory budget](data.md#output-inventory-limits). This check covers the graph definition and the work to build and read its output contracts. Each `fan_out` counts all declared slots, even when a run would supply fewer items. Lower `max_items`, declare fewer outputs or shorten large prompts, then repeat preflight. The [diagnostic](../tests/api/test_deployment_inventory.py) appears under `error.details.errors` at `graph.nodes`.

For a supported Personal graph that requests Codex MCP, the text summary explains the [user configuration requirement](trust.md#trusted-personal-coding) and asks the operator to check tool availability separately. The CLI uses the submitted graph and the returned executor status. It does not inspect the operator's files, contact an MCP server or change the JSON report.

The CLI prints the report in either output mode and exits 0 when `installation.valid` is true or 1 when it is false. The [client checks](../tests/api/test_preflight_clients.py) compare the HTTP, CLI and MCP reports and verify the returned IR digest. No version, default, run, permission or worker reservation changes. The service still authorizes publication and start independently, applies graph protection, checks actual inputs and rechecks execution eligibility.

### Publish a graph from Git

Use the [support topic graph](../examples/support-topic/graph.py) with a Codex-compatible installation. Set `KORA_URL` and your own `KORA_TOKEN`. The author needs Editor in `default`. Deployment takes its namespace and graph name from the compiled document. Check both in review.

From a trusted checkout, set `REVIEWED_COMMIT` to the full lowercase ID from that review. The [example script](../examples/graph-from-git.sh) reads a regular Python file of at most 64 KiB from the local commit. It ignores edits, the staging area and Git replacement objects. Compilation stays local. Only the compiled JSON goes to Kora.

```sh
(
  set -eu
  commit=${REVIEWED_COMMIT:?Supply the reviewed commit ID}
  release=$(mktemp -d)
  printf 'Private release files in %s\n' "$release"
  examples/graph-from-git.sh "$commit" examples/support-topic/graph.py > "$release/graph.py"
  kora compile "$release/graph.py" --format json > "$release/graph.json"
  kora deploy "$release/graph.json" --json > "$release/$commit.json"
  cat "$release/$commit.json"
)
```

Keep the source, JSON and successful receipt together in private storage. The filename links the receipt to the commit on the author's side. The compiler records the file's SHA-256 in `meta.source_digest`. Kora does not verify the Git review or store the commit ID. Identical files in different commits can produce the same release.

You can also run `kora deploy graph.py --json` directly. The CLI compiles the Python DSL statically on the authoring machine without executing the file. It sends the compiled definition only after compilation succeeds.

Give your teammate the namespace, graph name, `number` and `graph_version_id` from this publication. With their own credentials, Viewer and Operator access, an enabled graph account and a confirmed team execution profile, they can inspect the release and start it.

```sh
kora launchable-graphs support_topic --namespace default --json
```

Check that both the number and ID match the receipt and that `params_schema` requires `message`. Stop on a mismatch. Replace `gv_ID` with that ID.

```sh
kora trigger support_topic --namespace default --graph-version gv_ID \
  --param 'message="Late delivery"' --json
```

Before publishing, `kora run` checks the supplied parameters against the local graph schema. A refusal exits with status 1 and `API003` without publishing a version or changing the default. The service still validates each start. If deployment succeeds and the start request fails, human output identifies the published or reused version. A newly published version became the default even if the start failed. Use the printed [rollback command](#switch-the-default-version) with the ID from the previous receipt. The CLI preserves the API error envelope with `--json`.

For authoring MCP, call `kora_compile` with the extracted Python file’s `path` and `format` set to `json`. On success, write the compiled document in `structuredContent` to a local JSON file. Call `kora_deploy` with that file’s path, such as `{"path": "/work/release/graph.json"}`. The deploy tool reads the compiled file itself. Use [operating MCP](#start-a-published-graph) for inspection and submission.

For an existing compiled YAML definition, use `kora deploy graph.yaml --json` or pass the same path to `kora_deploy`. Both clients accept one regular UTF-8 file up to 4 MiB. They read JSON first. The `.yaml` and `.yml` extensions also allow a single YAML 1.2 document with string keys and JSON values. Dates and timestamps stay strings. Quote text that resembles a boolean, number or null. Tags, anchors, aliases, merge keys, duplicate keys and nonfinite numbers are rejected locally.

Preserve array order and value types when converting a definition. Publication and client verification sort object keys recursively when hashing the IR. The deployment hash uses the same ordering for both the IR and the execution contract. The execution contract digest pins the exact stored contract, including on a reused receipt. The stored IR keeps the first publication’s field order, including node and input order. Reusing the version leaves that order intact. A supplied source digest identifies the original source bytes. Without one, the IR digest serves as the source digest. Historical stored versions retain their original bytes and digest. Equivalent YAML and JSON reuse the same release under the same execution contract. The clients send JSON to the API, which checks the full request against its 4 MiB limit and validates the graph. Compilation still produces JSON.

The shared client checks the returned `ir_digest` against the submitted definition and an accepted run's version against any explicit selection. A mismatch yields `CLT003` with an unknown outcome. Check server state before retrying. If the original start included a key, reuse it with the same arguments to recover the receipt.

The [two-commit test](../tests/team_authorization/test_git_release.py) uses separate users and a test execution profile. It stops at run acceptance. Repeating a deployment with the same definition and execution contract reuses its active version. With versions 1 and 2 both active, publishing version 1 again returns its ID. The catalog and a new unpinned start still select version 2.

### Stage a team release candidate

Use a local OIDC team stand with synthetic data and no worker binding. For Claude Code set `KORA_TEAM_WORKER_HARNESS=claude` and use `harness=Harness.CLAUDE`. For Pi set `KORA_TEAM_WORKER_HARNESS=pi` and use `harness=Harness.PI` in the graph. [Upgrade the database](data.md) to `attempt_patches_0047`. Publish A first, for example [support_topic](../examples/support-topic/graph.py), and enable its graph account. A must be the active default with one team Codex, Pi or Claude Code step matching the installation, a literal prompt, no tools or secrets and a structured result. Protection is optional. Other graphs keep the usual publication and default selection behavior.

Run `kora candidates support_topic --namespace default --json` with Editor or Viewer access. Give the installation owner the returned `namespace_id`, `graph_id`, `default_version` and `revision`. A graph without protection history starts at revision zero.

The owner sets `KORA_TEAM_GRAPH_PROTECTION` on `kora serve-team` and restarts it. Use one strict JSON object of at most 16 KiB. Replace the example IDs, exact OIDC identity and lowercase SHA-256 digests of the approved suite and rules files. Keep the original files private. This step pins their bytes by digest. It neither loads the files nor executes an evaluation.

```json
{
  "action": "protect",
  "namespace_id": "01K00000000000000000000001",
  "graph_id": "01K00000000000000000000002",
  "expected_graph_version": "gv_01K00000000000000000000003",
  "expected_revision": 0,
  "suite_digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "rules_digest": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "decision_makers": [{"issuer": "https://identity.example.org", "subject": "reviewer"}]
}
```

Check the status again. Expect `protected` and a new revision. Keep this setting on each restart. An exact replay preserves the revision. To change the pins or the one to eight named people, supply the current revision and default in a new command. Stale changes and attempts to protect a second graph fail startup. Without the setting the graph stays protected and status shows `locked`. Restore the setting to resume staging. Also check the graph account if staging is locked.

As an Editor, change only the prompt in a private copy of A. Use the actual revision in place of `1`.

```sh
kora compile candidate.py --format json > candidate.json
kora stage-candidate candidate.json --expected-revision 1 --json
kora candidates support_topic --namespace default --json
```

| Operation | HTTP under `/api/v1/namespaces/{ns}/graphs/{graph}` | MCP | Python client |
| --- | --- | --- | --- |
| Inspect protection and recent receipts | `GET /candidates` | Operating `kora_candidates(namespace, graph)` | `await client.candidates(namespace, graph)` |
| Register for trial | `POST /candidates` | Authoring `kora_stage_candidate(path, expected_revision)` | `await client.stage_candidate(namespace, request, expected_revision=revision)` |

POST takes the deploy JSON object (`graph`, compiled `ir`, empty `resources`) plus `expected_revision`. The complete request and canonical graph each have a 128 KiB limit. The CLI also accepts a Python graph. Authoring MCP accepts compiled JSON or YAML. The [team console](console.md#staging-a-prompt) accepts compiled JSON. The API validates the same deployment profile and rejects changes to inputs, outputs, node identity or other graph settings.

Success returns HTTP 200 with an `rc_` ID, graph, trial number, registration revision, author ID, timestamp and digests. After a lost response, check the newest 32 receipts or resubmit the identical document with the current revision. Replay preserves the original author and receipt even across protection updates. Different source or deployment evidence for the same trial conflicts. A revision accepts up to 32 distinct trials. On 409, recheck the revision, account, settings and history. An owner can deliberately open a new revision with the same pins.

An expired browser session returns 401. Losing the required grant returns 403. A missing graph or inactive default returns 404, while invalid candidate input returns 422. Invalid stored graph metadata returns 500. When the database is unavailable (503), check the history once service resumes before resubmitting.

While protected, ordinary deploy (including from Git) can reuse A only. A changed deployment and direct `set-default` return 403. Existing active releases retain their IDs and explicit pins. Candidates stay out of the catalog, triggers, schedules, webhooks and capacity calculations. Registration cannot start a run, approve a result, promote or roll back a release.

To return to ordinary publication, the installation owner replaces the setting with the following command using the same IDs and current revision, then restarts the server.

```json
{"action":"deactivate","namespace_id":"01K00000000000000000000001","graph_id":"01K00000000000000000000002","expected_revision":1}
```

Verify `unprotected` and a higher revision before removing the setting. Deactivation keeps A and the history, invalidates the old revision and works even if the account has been disabled. To protect the graph again use the latest reported revision. [Offline checks](../tests/team_authorization/test_candidates.py) cover restart, recovery and concurrent requests on both databases.

### Review one run and compare recordings

[Run review](run-review.md) exposes GET and POST on `/api/v1/namespaces/{ns}/runs/{run}/review` through HTTP, Console, `kora eval review` and `kora_run_review`. Reading timing and costs is independent of initiating an assessment. Recorded comparisons do not stage or start a candidate. For `API003`, inspect `error.details.errors[].path` and `message` for the malformed field, the 64 KiB request limit or an incompatible graph. Local command validation reports the field in `error.location` and `error.details.field_path`.

With a versioned review rule, an eligible operator can use [saved judge settings](run-review.md#save-an-ai-judge-for-a-step) on the same review route. GET supplies the verified checker, step and current revision. POST with `action=judge_settings` changes the operator's choice for this version. Only an assessment can request a verdict. The service and worker still enforce their evidence and provider limits.

### Evaluate a recorded team candidate

The [offline example](../examples/support-topic/evals/README.md) uses a trusted local composition with one protected graph and a recorded Codex worker. Resolve its name from the protected namespace and graph ID. The example calls it `support_topic`. Another compatible graph can have its own name. Checker identities and evidence requirements stay fixed. The default installation leaves this surface disabled. Pi installations can stage Pi candidates but cannot run these recorded evaluations or make these release decisions. The API accepts JSON documents only. Keep file paths on the client.

A [checked pair](evals.md#paired-staging-evaluations) uses the same routes with `rules.check` set to `support_topic.quote.v1`. Its observations include the typed topic and quote plus verified `evidence` on complete answers. A candidate can block release with `wrong_topic`, `unmatched_quote` or both. The API rereads the original sources at decision time.

Reports contain one pair per case in suite order for each repeat, up to eight pairs. Clients check each completed answer against the checker and bind quote evidence to the original case message and the corresponding version’s prompt and execution contract. Topic-only answers omit evidence. Unavailable results retain their status without an answer or evidence.

Use the following operations under `/api/v1/namespaces/{ns}/graphs/{graph}`. Substitute the protected graph name for `support_topic` in the CLI examples. The OIDC Console uses the same operations under `/console/api/v1` with a live session, same-origin checks and CSRF protection. Responses use `no-store`.

| HTTP | CLI | Operating MCP | Python client |
| --- | --- | --- | --- |
| `GET /evals` | `kora eval reports support_topic --json` | `kora_evaluations(namespace, graph)` | `await client.evaluations(ns, graph)` |
| `GET /evals?plan=ev_ID` | Add `--plan ev_ID` | Add `plan` | Add `plan=plan_id` |
| `POST /evals` | `kora eval action support_topic --json` with JSON on stdin | `kora_evaluation_action(namespace, graph, command)` | `await client.evaluation_action(ns, graph, command)` |

The [wire models](../src/kora/models/evaluations.py) bound the command to 32 KiB, the response to 256 KiB and the listing to the newest 32 plans. Viewer can see selection metadata. Opening a report also requires transcript access. Each plan includes up to eight pairs and seven action receipts. An expired report returns 409. Fetch the listing separately for emergency rollback.

The listing returns each plan's ID, number, candidate ID, revision, digest, state and `operator_action`. This hint is `start` for an unexpired confirmation on the current revision with the same active graph account revision, an available worker and no active evaluation, `stop` for the active running plan, and `null` otherwise. Only Operators receive non-null hints. A hint grants no rights. The server checks the actor, selection and plan again on submission and checks full eligibility before starting. The listing carries no examples, answers or reasons.

Every command includes `action`, a caller-chosen `key` of up to 64 ASCII letters, digits, dots, underscores or hyphens starting with a letter or digit, and the current `expected_revision`. Except for `propose`, include `plan_id` and `plan_digest` from the listing or rollback offer. Where required, supply a nonblank reason of at most 256 characters on one line without ASCII control characters.

| Action | Additional fields | Current authority |
| --- | --- | --- |
| `propose` | `candidate_id`, `suite`, `rules` | Editor, Viewer and transcripts |
| `confirm` | `reason` | Independent named decision maker |
| `start` | None | Operator |
| `stop` | `reason` | Operator |
| `reject`, `release` | `reason`, `report_digest` from the reviewed report | Independent named decision maker |
| `rollback` | `reason`, `previous_version` from the current rollback offer | Named Editor and Viewer |

Each successful action returns HTTP 200 with a staging receipt, actor, action, timestamp, plan, version IDs and resulting selection revision. Send the identical command and key to recover a lost receipt after reauthentication. A key belongs to one graph, identity and request. A conflicting replay, stale selection, wrong digest or ineligible decision returns 409. After a conflict read the current report before choosing another action. Missing permission returns 403. The [decision checks](evals.md#paired-staging-evaluations) run on the server for every client.

### Run a synthetic experiment

The [recorded queue](experiments.md) uses the same graph path and authorization as paired staging. Use `/api/v1/namespaces/{ns}/graphs/{graph}` as the prefix with the same protected name. The Console uses the session equivalent with same-origin and CSRF checks.

| HTTP | CLI | Operating MCP | Python client |
| --- | --- | --- | --- |
| `GET /experiments` | `kora experiment show support_topic --json` | `kora_experiments(namespace, graph)` | `await client.experiments(ns, graph)` |
| `GET /experiments?queue=labels` | Add `--labels` | Set `labels=true` | Set `labels=True` |
| `POST /experiments` | `kora experiment action support_topic --json` with JSON on stdin | `kora_experiment_action(namespace, graph, command)` | `await client.experiment_action(ns, graph, command)` |

Each [command](../src/kora/models/experiments.py) has an `action` and a unique `key`. Send up to 32 KiB. The response is bounded to 256 KiB. Reuse the same request to recover a receipt. Access denial returns 403, a stale binding or conflicting retry returns 409 and an invalid command returns 422.

| Action | Additional fields |
| --- | --- |
| `authorize` | Paired `plan_id`, plan digest as `digest`, `report_digest`, `reviewer_id`, `role`, `hypothesis`, `minutes` and ordered `cohort` of message objects |
| `deliver` | Series `plan_id` and `digest`, opaque `ticket` and `source` with a single `message` field |
| `pause`, `resume`, `stop`, `finalize` | Series `plan_id` and `digest` |
| `label` | Blind `item`, current `revision` and `label` with a single `topic` field |

Always reread the paired report before a release. Its digest includes the experiment binding. A report with `experiment_decision` equal to `descriptive_uncertainty` requires `acknowledge_uncertainty` set to true on the separate evaluation release command. The decision receipt records that acceptance.

### Switch the default version

Suppose release B replaced A on an unprotected graph and a teammate has already started B. To roll back, use the `graph_version_id` values from the two publication receipts. Replace `gv_A` with the desired version and `gv_B` with the expected current default. This requires the same [publication rights](trust.md#namespace-roles) as deploy.

```sh
kora set-default support_topic --namespace default \
  --graph-version gv_A --expected-graph-version gv_B --json
```

In authoring MCP call `kora_set_default` with `namespace`, `graph`, `graph_version` and `expected_graph_version`. For HTTP, send the last two fields as a JSON object to `PUT /api/v1/namespaces/default/graphs/support_topic/default-version`. Success returns 200 with `graph`, `number` and `graph_version_id`. An active, compatible target from the same graph is required. An absent or inactive target returns 404. A stale expected ID returns 409 (`API002`), including on a repeated B-to-A request after A became the default. After a conflict or a lost response, check the catalog with Viewer access before deciding whether to switch again.

Check that `kora launchable-graphs support_topic --namespace default --json` shows A and its input schema. Omitting `--graph-version` now starts A. An explicit request for active B still starts B. A [weekly schedule](#schedule-a-weekly-report) pinned to B keeps B. A retry of the original unpinned start with the same key and inputs returns its B receipt. The [offline worker test](../tests/team_authorization/test_team_worker.py) completes that run after rollback and reads the same B result after reopening the database.

A new release C becomes the default. Reusing A or B leaves the default unchanged. Before the first switch, the highest stored number is the default. If the default becomes inactive, the catalog hides the graph and new unpinned starts fail. Use the inactive default's receipt as the expected ID to select an active release. Kora never switches to an older release automatically.

### Start a published graph

With `KORA_URL`, `KORA_TOKEN` and `KORA_NAMESPACE` set, inspect the graph before starting it. For the [weekly report](../examples/weekly-report/graph.py), replace `gv_ID` with the `graph_version_id` from the details and `run_ID` with the accepted receipt's `run_id`. The final step uses the [console](#open-a-saved-run-on-a-personal-mac).

```sh
kora launchable-graphs
kora launchable-graphs weekly_report
kora trigger weekly_report --graph-version gv_ID --json \
  --param 'messages=[{"id":"M1","customer_id":"C1","text":"Late delivery"}]'
kora open run_ID
```

Use `--json` on either discovery command for the API response. The operating MCP tool `kora_launchable_graphs` takes `namespace` for the list and also `graph` for details. Pass the details' `graph_version_id` as `graph_version` to `kora_trigger`. A later deployment or rollback can change the next lookup. Pinning the version preserves the schema you inspected.

By default, `kora run`, `kora trigger` and `kora_trigger` request a new run each time. The [API](../src/kora/api/run_trigger_route.py) generates a fresh key when the client omits `Idempotency-Key`. If a response is lost, check `kora runs` before resubmitting. The CLI warns about uncertain delivery in human-readable output.

For [scripted retries](../docs/src/content/docs/runs.md#retry-a-start-from-a-script), supply an optional `--idempotency-key` (MCP `idempotency_key`) on the first request. Choose a unique key for each intended start. Replaying an accepted start with the same key and arguments returns the original receipt with `status: pending`, even after the run finishes. Check `kora runs` or `kora events run_ID` for the current state.

Add `--wait` to `kora trigger` to wait for the accepted run or use `kora result run_ID --wait` to resume waiting. Like `kora run`, both commands poll run events for up to 120 seconds by default and fetch the result when the run finishes. Set `--timeout` to 1–600 seconds to change the wait. A timeout or Ctrl-C stops waiting without cancelling the run. After `run` or `trigger --wait` receives an accepted start, Ctrl-C with `--json` prints that receipt to stdout, sends recovery guidance to stderr and exits with status 130. This receipt describes acceptance. Use `kora result` to retrieve the final output.

A validation refusal (HTTP 422, `API003`) does not consume the idempotency key. For personal runs and team runs with Claude Code, Codex or Pi, the canonical JSON encoding of `params` may use at most 65,536 bytes. Exceeding this limit returns `field_path="params"`, `rule="byte_limit"` and `expected="at most 65536 bytes"` in `error.details`. Correct the inputs and resubmit with the same key.

An overlap skip returns HTTP 200. HTTP 201 means the server created a run. If a 201 response claims a skip, the CLI and MCP report `CLT003` and treat the outcome as unknown. Check the run list before retrying.

If concurrent starts on one API instance find no receipt for the same namespace, graph and key, the later request waits for the first within the five-second read budget. Each request checks authorization and the saved receipt. When the first creates a run (201), a matching request returns the same run ID (200). Different arguments return 409 (`API004`). A full backlog returns 409 (`API002`). If the wait expires or preparation is unavailable, retry the 503 (`API011`) with the same key and input.

Omit `graph_version` to use the default. The [MCP tool](../tests/client/test_graph_receipts.py) rejects explicit `null` for `graph_version` or `idempotency_key` before sending a request. Values inside `params` follow the graph's schema.

To inspect the version pinned by a run, use `kora launchable-graphs weekly_report --graph-version gv_ID --json`, `await client.get_launchable_graph("default", "weekly_report", graph_version="gv_ID")` or operating MCP `kora_launchable_graphs(namespace="default", graph="weekly_report", graph_version="gv_ID")`. These send `GET /api/v1/namespaces/default/launchable-graphs/weekly_report?graph_version=gv_ID`. Omitting the selector on the details route reads the active default.

An explicit lookup can return an active or retired release without changing the default. A missing version or a version outside the readable namespace and named graph returns 404 (`API001`). Duplicate or malformed selectors return 422. Clients check that the returned version matches the request. A retired version remains ineligible for starts and default selection.

The list, details and topology require current namespace read access (Viewer in team mode). They check the selected version against the saved execution contract and the current installation. An incompatible version is omitted and its details return 404. A failed integrity check fails the read. Only details include `params_schema`. It preserves references as declared, including references to separately defined artifact types. The trigger validates the supplied object against the full saved schema. The responses omit the executable definition, prompts, supplied inputs and run history. Starting a run checks Operator access, version status, inputs and capacity separately.

A list page examines up to `limit` graph names (1–100, default 100) and checks at most ten active versions. If another check as slow as the longest one on this page would reach the snapshot deadline, the server returns the checks already completed and a cursor before the next graph. Continue with the same limit and `cursor` set to `next_cursor` until it is null, even after an empty page. Each page uses a new snapshot and rechecks access. Reads have a five-second deadline and a 1 MiB response limit.

The API checks namespace access, the request body and selectors before a list, details or topology request can wait for graph preparation. Up to four reads per API instance can wait. Waiting holds no database connection. After waiting, the API rechecks the bearer or session identity and namespace access before reading the graph in a fresh snapshot. All steps share the original five-second deadline.

Writes still fail fast when the preparation slot is busy. If a write competes with queued reads, the next reader gives a retry up to 50 milliseconds to take the free slot. A full queue, an expired wait or preparer shutdown returns HTTP 503 (`API011`). Retry the read with the same selectors. Once admitted, a read that exceeds its time or size budget returns HTTP 409 (`read_budget_exceeded`).

On HTTP 503 (`API011`), `kora deploy` and the deployment step of `kora run` retry the same version request up to three times, waiting 100, 250 and 500 milliseconds. The CLI never retries a start automatically. If the service stays busy, human output identifies the failed step. If the start included a key, retry with the same key and arguments. Otherwise check for an existing run first.

The CLI, operating MCP and [console](../web/tests/browser/graph-launch.ts) reject the entire [catalog page](../tests/client/test_graph_pages.py) with `CLT003` if graph names repeat or arrive out of order, two graphs share a `graph_version_id`, the page exceeds the requested limit, or `next_cursor` repeats the supplied cursor. Different graphs can have the same version number. An empty page with a new cursor is valid.

### Inspect a graph version

Use the `graph_version_id` from the event page to read its [topology](../src/kora/models/graph_topology.py). The version is required, including when it happens to be the default.

```sh
kora launchable-graphs weekly_report --graph-version gv_ID --topology --json
```

This calls `GET /api/v1/namespaces/default/launchable-graphs/weekly_report/topology?graph_version=gv_ID` in the default namespace. The Python client exposes `await client.get_graph_topology("default", "weekly_report", graph_version="gv_ID")`. In operating MCP, pass `namespace`, `graph`, `graph_version` and `topology=true` to `kora_launchable_graphs`. The [same release and access checks](../tests/api/test_graph_topology.py) apply to retired versions. Unknown, inaccessible or incompatible versions return 404. A missing, repeated or malformed selector returns 422. Exceeding the five-second or 1 MiB read budget returns 409 without a partial map.

The response identifies `graph`, `graph_version_id` and `number`. It contains a `root` body and a `subgraphs` object keyed by definition name. Each body contains two arrays.

- `nodes` lists steps in identifier order with each local `id`, its `kind` and the referenced `body` name for a subgraph or fan-out call. Other nodes have a null body.
- `edges` links each `source` to a `target` within the body. The `kinds` combine `input` for a producer, `control` for an explicit dependency and `branch` for a possible destination. For input bindings, the optional `input` field names the target port. Bindings appear in declaration order for each target, including separate ports fed by the same source. A subgraph branch can target the action `$fail_attempt`. It has no node instance.

The projection omits input values, conditions, commands and configuration. Only a recorded branch selection identifies a chosen target. A missing event on one page leaves the step's state unknown.

### Schedule a weekly report

The [Friday report walkthrough](../examples/friday-report/README.md) shows how to check a manual run with MCP, schedule the verified version through the personal CLI and compare the saved result in both clients. You can replay the entire example offline.

Use the exact active version from `kora launchable-graphs weekly_report`. The following example submits the **same** message every Friday at 09:00 in Moscow. Supply the fixed inputs you want to repeat. A new deployment leaves this schedule unchanged. The service must be running with its scheduler and the matching execution profile.

```sh
kora schedule set weekly_report --graph-version gv_ID \
  --cron "0 9 * * FRI" --timezone Europe/Moscow \
  --param 'messages=[{"id":"M1","customer_id":"C1","text":"Late delivery"}]'
kora schedule show weekly_report --json
kora schedule pause weekly_report
kora schedule resume weekly_report
```

Each command accepts `--namespace` and `--json`. The operating MCP tool `kora_schedule` takes `namespace`, `graph` and `action`. For `set`, pass `graph_version`, `cron` and `timezone` (IANA name). Optional fields are `params` (defaults to `{}`), `misfire` (`skip` by default or `fire_once`) and `misfire_grace_seconds` (60–86400, default 300). The CLI exposes the policy as `--misfire` and `--misfire-grace`. All four operations require a user bearer credential. See [schedule permissions](trust.md#schedule-permissions).

The cron fields are minute, hour, day of month, month and weekday. They accept integers, wildcards, lists, ranges and steps on wildcards or ranges. Month and weekday names use case-insensitive three-letter English abbreviations. Sunday is 0 or 7. When both day fields are restricted, either match suffices. The macros `@hourly`, `@daily`, `@weekly` (Sunday), `@monthly`, `@yearly` and `@annually` select local period boundaries. Invalid expressions and impossible dates return `API003` with rule `invalid_cron`. See [occurrence handling](execution.md#weekly-occurrences) for clock changes and downtime.

If `kora schedule set` lacks required options, it exits with status 2 and lists the missing flags on stderr or in the JSON error on stdout with `--json`. With all three required options present, `--json` reports an invalid value as `API003` on stdout without echoing the value.

| Action | HTTP under `/api/v1/namespaces/{ns}/graphs/{graph}` | Effect |
| --- | --- | --- |
| `set` | `PUT /triggers/cron` | Send the settings including `params` as JSON. Validate the release and inputs before saving. New schedules start active. Updating a paused schedule saves the new settings and keeps `paused=true` until explicit `resume`. Repeating the same settings with the same credential preserves the cursor and pause state. |
| `show` | `GET /triggers` | Return an empty `items` array if no schedule exists. |
| `pause` | `POST /triggers/cron/pause` | Stop future starts. Previously accepted runs continue. |
| `resume` | `POST /triggers/cron/resume` | Resume with the next future occurrence and the original initiating identity. |

Successful responses contain `items` with at most one `cron` entry. A mutation by an Operator without Viewer returns an empty array. It shows the version, local settings, pause state, UTC `next_fire_at` (null while paused) and `last` (null before the first occurrence). The last outcome records scheduled and observed UTC times, version, run ID for acceptance, reason for a skip or rejection and the limit and usage on saturation. No input values or credentials are returned.

When `last` is present, the human-readable `kora schedule` summary labels `last.scheduled_at` as scheduled and `last.at` as observed alongside the outcome and its run ID or reason.

The CLI and MCP check any returned settings against `set` and verify the pause state after `pause` or `resume`. The next occurrence must agree with the pause state. A contradiction yields `CLT003` with an unknown outcome. Check the saved schedule with Viewer access before retrying.

Use `kora result run_ID --json` to read a completed report with result access. The [offline example](../tests/api/test_report_scenario.py) uses controlled time and a recorded agent.

### Receive a local webhook

Enable the [personal HTTPS console](#open-a-saved-run-on-a-personal-mac) with `KORA_API_WEBHOOK_SECRETS` set to the absolute path of a separate private directory owned by the API user. Leave the variable unset to omit the webhook routes. Use `KORA_TEAM_WEBHOOK_SECRETS` on the OIDC-enabled Team server. Its primary origin and the peer address seen by the application must both use `127.0.0.1`. This stage accepts only direct HTTPS requests on `127.0.0.1`. Keep the listener private.

For example, after publishing the feedback graph, bind a sender called `orders`. Use `--namespace` or `KORA_NAMESPACE` for the namespace. All four commands support `--json`.

```sh
kora webhook set feedback orders --json
kora webhook show feedback orders
kora webhook pause feedback orders
kora webhook resume feedback orders
```

The operating MCP tool `kora_webhook` takes `namespace`, `graph`, `trigger_name` and `action`. Use graph names and trigger names of up to 64 lowercase ASCII letters, digits or underscores, beginning with a letter. Management requests use a user bearer credential, no body and no query. See [webhook permissions](trust.md#webhook-permissions).

| Action | HTTP under `/api/v1/namespaces/{ns}/graphs/{graph}/triggers/webhooks/{trigger_name}` | Effect |
| --- | --- | --- |
| `set` | PUT at the binding path | Create a binding or update its initiating identity. Preserve its ID, receipts and pause state. |
| `show` | `GET /status` | Return the binding if present. |
| `pause` | `POST /pause` | Refuse deliveries and retries. Accepted work continues. |
| `resume` | `POST /resume` | Use the saved initiating identity again. |

A successful response has status 200 and an `items` array with at most one entry containing `name`, `binding_id` and `paused`. An Operator without Viewer receives an empty array on mutation. If a returned name or pause state contradicts the command, the clients report an unknown outcome (`CLT003`). Check the binding with Viewer access before retrying. Provision the [private signing key](trust.md#webhook-permissions) using the returned binding ID. The binding cannot accept deliveries without it.

Send `POST /api/v1/hooks/default/feedback/orders` with the graph parameters as the JSON body, up to 4 MiB before graph-specific limits. The [receiver](../src/kora/api/webhook_delivery.py) verifies the original bytes before parsing them. The sender supplies three [Standard Webhooks](https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md#symmetric-signature-scheme-hmac-sha256) headers, each exactly once.

| Header | Value |
| --- | --- |
| `webhook-id` | A unique delivery ID of 1 to 128 ASCII letters, digits, underscores or hyphens. Reuse it on retries. |
| `webhook-timestamp` | Decimal Unix seconds within five minutes of the API clock. Refresh it and sign again for a late retry. |
| `webhook-signature` | `v1,` followed by the standard Base64 HMAC-SHA256 of `id.timestamp.body`. Use the decoded key bytes. A space-separated list may contain several signatures, up to 1,024 bytes total. |

The body contains parameters only. It cannot select a version, supply grants or override secret enforcement. Ordinary deliveries use the active default at acceptance. For the [configured repair label](architecture.md#receiving-a-checkout-repair-request), the server selects the pinned repair version even if the default changes. The default overlap policy for webhooks is `queue`. A new run returns 201. A skip or a [saved receipt](data.md#webhook-receipts) returns 200, including after changing the default. An HTTP 200 replay of an accepted delivery returns the original receipt with `status: "pending"` even after the run succeeds. A separately authorized reader can check the current state with `kora events run_ID` and read successful output with `kora result run_ID`.

Invalid authentication returns 401 (`API007`). Paused bindings and lost permission return 403. Invalid inputs return 422. Reusing a delivery ID with different canonical parameters returns 409 (`API004`). A full backlog returns 409 (`API002`) without consuming the ID or capacity. Retry a transient failure with the same ID and parameters.

The [GitHub label adapter](../examples/ci-intake/github-label.md) sends the same three headers and a bare parameter object to `POST /api/v1/hooks/{ns}/{graph}/{trigger_name}` on the loopback Team listener. With a [product binding](architecture.md#receiving-a-checkout-repair-request), the adapter requires the administrator's private `product` settings for the route names, exact Actions job and local parameters. Without that binding it accepts only the checkout example, using `default/review_checkout_repair/checkout_issue`, `e2e-checkout` and the tutorial inputs. GitHub supplies no parameters.

The binding ID, owner and [derived delivery ID](data.md#webhook-receipts) must match the server configuration. A mismatched owner or delivery is forbidden. The sender accepts only an accepted run receipt for the pinned version. The Inbox form shows the requesting GitHub user ID, issue number, repository ID and failed attempt beside the local change. If publication is configured, the reviewer also sees the destination and whether it is simulated or live.

### Graph access from the console

When both the console and graph services are enabled, the [console](../src/kora/api/console_routes.py) serves the same list, details, version topology and manual start under `/console/api/v1/namespaces/{ns}`. These session routes stay outside OpenAPI. They require same-origin requests with a live session, reject Authorization headers and disable caching. The public routes still require bearer authentication.

The HTML advertises the version reader with the `kora-topology` meta tag set to `enabled`. The console matches the graph name, version ID and number to the event page before displaying a map.

The details route accepts the same optional `graph_version` selector. The response adds an advisory `X-Kora-Start` header. Only `request` enables the form. A missing grant returns `denied`. A retired release or an unconfirmed team execution profile returns `unavailable`. A signed-in operator can use a direct OIDC session or a console link from the CLI. The browser never needs the bearer token.

For the configured recorded evaluation target, the session details response includes `X-Kora-Evaluations: recorded` when the namespace ID, graph ID and name match. The exact classifier also gets `X-Kora-Experiments: recorded`. These display hints confer no access. They are absent from bearer responses, topology and retired versions.

The console POST requires the configured origin, matching CSRF cookie and header, an idempotency key and a JSON body pinning `graph_version`. It rejects secret enforcement overrides and query parameters. The server rechecks the session after reading the body. Both entry points share the [trigger handler](../src/kora/api/run_trigger_route.py), including permission, replay, graph account, input and capacity checks. Viewing a release or receiving a run ID grants no result access.

### Run identity

A request key identifies a delivery. A target key identifies the thing being worked on. A release identifies the graph to use. These values have different lifetimes.

Before starting work or returning a receipt, check the caller or configured trigger against the namespace and graph permissions. Resolve the [execution account](trust.md#graph-service-accounts) from the graph. Bind each request key to its inputs, selected graph version and run. Reject conflicting uses of the same key.

For manual starts, weekly schedules and signed webhooks, send large whole numbers as JSON integers. For example, `9007199254740993` stays exact. A number with a decimal point or exponent uses a finite double. If it converts to a whole number, both the double and its saved JSON spelling must preserve the original value. This rejects `9007199254740993.0`, fractions that round to an integer and nonzero numbers that underflow to zero. Exact values such as `1.0` and `-0.0` retain their floating-point representation. Floating-point tokens are limited to 1,024 characters.

The API returns 422 (`API003`) for invalid numbers before saving a schedule or creating or replaying a receipt. Integer rounding reports `number_precision`. Overflow, underflow to zero and overlong floating-point tokens report `number_range`. The error identifies the submitted field using bounded identifier segments and array positions under `params`, omitting the numeric value. A signed webhook with a non-object body reports `params`, `type` and `object`.

For triggers and schedules, the CLI and operating MCP server reject invalid numeric literals locally. The CLI names the affected `--param` when its key is safe to display. With `--json`, the CLI includes `field_path`, `rule` and `expected` in `error.details`. MCP returns a tool error with a bounded path and the same rule. Correct the input and retry with the same unused key or delivery ID.

A new start [rechecks the prepared version](../tests/engine/test_start_acceptance.py) under the writer locks. An unpinned start must still select the same default. The version must still belong to the graph, be active and match the execution contract digest used for preparation. PostgreSQL holds a shared row lock through commit. SQLite serializes writers. A matching authorized receipt is replayed before these checks, even if the version has since been retired.

Apply overlap and backlog limits to interactive submissions, schedules and webhooks. Each target has its own run.

### Errors and read projections

Use the [structured error models](../src/kora/models/errors.py). Retain the machine-readable code, safe details and applicable request identity. Separate invalid input, denied access, conflicts, overload and an unknown outcome. A client must not present unavailable evidence as an empty successful result.

The HTTP clients recognize the server's ULID and 32-character lowercase hexadecimal request IDs alongside `req_` IDs. A single valid response header identifies the exchange. A different valid ID in a replayed error identifies the original request. Omit an ID containing the client credential from diagnostics.

When a graph rejects parameters, a caller with namespace read access receives HTTP 422 (`API003`) with a bounded `details.field_path`, `details.rule` and optional `details.expected`. The expectation uses up to 128 printable ASCII characters from a published schema constraint or a fixed report check. For example, a duplicate message can report `params.messages[5].id`, `duplicate_message_id` and `unique identifier`. Numeric bounds can report `>= 0`. Enum and constant checks name the rule without listing values. The expectation is null when no safe, bounded description is available. A path uses declared fields and array positions only. An unknown property stops the path at its containing object. For `additionalProperties`, the expectation lists the schema’s allowed properties in sorted order when the complete list fits the printable ASCII limit. No rejected values, unknown keys or exception messages appear. A caller without read access gets no schema details.

Run and event pages report `invalid_cursor` for an invalid or mismatched cursor, `invalid_limit` for a page size outside 1–100 and `unsupported_option` for a follow request. Weekly schedules report `invalid_timezone` for an unknown IANA time zone. These 422 responses identify the option by name and omit the supplied value.

The Python client and operating MCP check run and artifact IDs locally. A client-side `API003` reports `origin=client` and a null `request_id`. The CLI and MCP also identify invalid label fields and suggest corrections without printing the supplied values.

Before reading client settings, the CLI validates run and artifact IDs used in API paths. A run ID must be `run_` followed by a 26-character uppercase ULID. An artifact ID must contain 1–255 ASCII letters, digits, underscores or hyphens. For an invalid ID, the CLI exits with status 2 and explains the field requirements without printing the supplied value. With `--json`, it returns `API003` with `field_path`, `rule` and `expected` in `details`.

Repeating any single-value option is ambiguous. The CLI rejects it before sending a request (`API003`, `unsupported_option`). Use a separate `--param` for each input. With `--json`, usage and configuration failures return a client error on stdout and exit 2 and 78 respectively.

The CLI exits with status 2 for malformed `kora runs` filters and for malformed cursors on `cancel --preview`, `inbox` and `bound-inbox`. It checks these before connecting. For `launchable-graphs`, `session`, `events`, `actions`, `artifacts` and `lineage`, the API validates pagination. When the API rejects a page request with HTTP 422, the CLI exits with status 1 and preserves the `API003` response with `--json`.

Apply namespace checks to every read, including later pages. Bind cursors to their request scope and stable position. Limit requested rows, bytes, work and in-flight reads. Reject an invalid position explicitly. A list or event envelope does not authorize fetching the transcript, credentials or raw artifact body.

Event pages and refusals send `Cache-Control: no-store`. Read history with `kora events run_ID` or operating MCP `kora_runs` with `mode="events"`, `namespace` and `run_id`. If you have only the run ID, call `kora_session` with `{}` to find accessible namespaces. Select the run’s namespace and follow `next_cursor` with `cursor` for older events. Graph, target, time and status filters apply only to `mode="list"`.

Each page includes `graph`, `graph_version_id` and `graph_version_number` from the run's pinned version. Public [run events](../src/kora/models/run_events.py) include the event ID, kind, time, actor, run ID and any node instance and attempt IDs. An event may also include the graph step's `node_path`, a `branch.selected` list of `selected_targets`, or an allowlisted `reason` such as `nonzero_exit`, `unknown_message_id` or `worker_shutdown`. A report that selects an unknown or repeated candidate records `unknown_candidate_id` or `duplicate_candidate_id` on the failed attempt, node and run. A service shutdown that interrupts a worker records `worker_shutdown` on those events. The projection excludes raw payloads, prompts, stderr and operator cancellation text. Cancellation reports `cancelled`.

For a scheduler `node.waiting` event with a node instance and no attempt, the optional `reason` reports the observation recorded when the wait started. `concurrency_limit` means a concurrency limit had been reached. `execution_recovery` means an earlier attempt in this run required recovery. The cause may have changed. Read only the event's bounded top-level `reason`. A missing, invalid or unrecognized value leaves the public reason null. Keep both codes out of failure reasons, including result conflicts. The CLI, operating MCP and Console preserve the codes and label their timing. Approval requests and signals retain their own events. Because strict clients validate `RunEvent.reason` against the closed allowlist, upgrade the service, CLI/SDK clients and Console together so older clients do not reject `node.waiting` events carrying the new codes.

For a subgraph branch, an explicit `$fail_attempt` selection identifies a rejected round. An empty list alone cannot establish that choice in older history. Check later wrapper and run events for another round or exhaustion.

A branch that exceeds a CEL data limit during projection or evaluation records `cel_bound_exceeded` on the failed node. The evaluation allows at most 256 values and 4,096 bytes across projected variables. Containers count as values. For example, `inputs.choice.ids` in the [request matcher](../examples/match-request/graph.py) can hold 253 short IDs when the three enclosing containers fit within the byte limit.

If a subgraph branch reads output bytes that differ from the published size or digest, the scheduler records `branch.output_rejected` with reason `integrity_error` once per branch instance. The branch stays pending until the scheduler can verify the output or execution stops. The event omits the output and its digest.

The CLI and MCP reject an entire [event page](../tests/client/test_event_identity.py) if any row identifies a different run. Both return `CLT003` without printing the unrelated events.

Installations with a result reader expose the saved JSON output of a successful run through `kora result run_ID --json` and `kora_result`. Both return the run, graph version, node path, public `attempt_id` (the same `att_` identifier used in history, costs and artifacts), status, output, usage and coverage. An Inbox item's stored attempt ID remains unprefixed. Usage rows have an empty `source`. Reads are limited to five seconds and 1 MiB.

For `GET /api/v1/namespaces/{ns}/runs/{run}/result`, an absent run, an inaccessible namespace or a run outside it returns 404 (`API001`). A Viewer gets 409 (`API002`) for a run without a successful outcome. The error has `details.next_action` set to `check_runs_or_events` and `details.reason` set to `run_in_progress` for pending or running, `run_failed` for failed or `run_cancelled` for cancelled. Of these result conflicts, only `run_in_progress` sets `retryable` to true. This check precedes any output read. Reading successful output requires `transcripts` and returns 403 without that grant. A saved result returns 404 (`API001`) when a required payload is explicitly marked missing or its saved retention period has elapsed. If storage cannot return or verify a payload recorded as present and within retention—including when a command run's trusted command-profile configuration (such as its executable path or `argv`) changed since the run—the read fails with 503 (`API011`). Retry the read; if it persists, inspect `kora runs` or `kora events run_ID`, check stored artifacts and verify the original trusted configuration without starting a new run.

For a failed or cancelled run, `details.failure_reason` carries the allowlisted terminal event reason when available, such as `duplicate_candidate_id`, `artifact_invalid`, `cel_bound_exceeded` or `cancelled`. Kora omits this field for runs in progress and when no safe reason is available. The CLI and operating MCP preserve the detail. In human output, `kora run`, `kora trigger --wait` and `kora result --wait` also show the failing `node_path` when the polled events identify it.

After a terminal failure, waiting again cannot produce a result. The CLI recovery hint for an accepted failed or cancelled run points to events and [attempt traces](#inspect-an-attempt-trace). To diagnose a failed run, find the failing step with `kora events run_ID`, list any published outputs with `kora artifacts run_ID` and check the submitted parameters with `kora inputs run_ID` if you have transcript access.

For a [personal comparison](execution.md#personal-comparison), the result identifies the command attempt. It includes the observed usage rows of the left agent followed by those of the right agent. Coverage takes the weaker completeness and retains both kinds of gap. The report observation uses the command attempt ID with a `report-` prefix and sequence zero when at least one observation exists. Its time is the older of the two observation times or unknown if either is missing. Use `cost` to inspect each attempt, including failed work.

When the console and the result reader are both enabled, the browser uses `GET /console/api/v1/namespaces/{ns}/runs/{run}/result` with no query parameters. This same-origin route shares the HTTP result handler, limits and `RunResult` response. It stays outside OpenAPI. Each read requires a live [console session](trust.md#namespace-roles) and enforces the same status and output permissions. The public API still requires a bearer token.

The [API](../src/kora/models/run_result.py) and [console](../web/src/api/runResult.ts) reject saved results whose `output` exceeds [16 levels](../src/kora/ir/json.py). The console checks both the run page and the result in an Inbox review. The `output` object counts as level one. Each nested object or array adds one level.

### Download a Team Git patch

The OIDC primary listener exposes [`GET /api/v1/namespaces/{ns}/runs/{run}/patches`](../src/kora/api/run_patches.py) and its same-origin `/console` counterpart. The operation is `list_run_patches`. Personal and service-only listeners omit both routes. A Viewer can list metadata for any visible run. A successful Git attempt can precede a later failure or cancellation. Blind experiments remain hidden.

With no query, return [`RunPatches`](../src/kora/models/run_patches.py) with `namespace`, `run_id`, an ordered `items` array of up to 512 summaries and `chunk: null`. Each summary gives `attempt_id`, `node_path`, `base_rev`, `size_bytes`, `sha256`, `empty` and `availability`. The SHA-256 is 64 lowercase hex characters over the original bytes. Empty means exactly zero bytes. A legacy worker can leave no summary.

| Availability | Meaning |
| --- | --- |
| `worker_only` | No server copy was requested for this attempt. |
| `restricted` | The viewer lacks transcript access. |
| `expired` | The earlier frozen transcript or artifact deadline has passed. |
| `available` | A server copy is present and the viewer may request it. |

To read one page, send both `attempt_id=att_ID` and `offset=0`. A page carries the same envelope, one matching summary, and a `chunk` containing `offset`, canonical `data_base64` and `next_offset`. The offset counts bytes, in multiples of 196,608. Follow the returned offset until null. An empty file returns one page with an empty string. Reject bodies, duplicate or unknown query keys, partial selectors and invalid offsets with 422. The response limit is 1 MiB per page. The read budget is five seconds.

Require both Viewer and transcript access for each page. Return 403 for a Viewer without transcript access, 404 for an inaccessible run or absent, local-only or expired file, 409 for an exceeded read budget and 503 for missing or inconsistent stored bytes. See [patch access](trust.md#team-patch-access). The result, events, artifact list and attempt trace carry no automatic copy of the patch. When an agent receives a change as an explicit input, the prompt and recorded messages can contain diff text.

| Client | Operation |
| --- | --- |
| CLI | `kora patches run_ID --namespace default --json` lists summaries. Add `--attempt att_ID --offset 0` to read a page. |
| CLI file | `kora patches run_ID --namespace default --attempt att_ID --output review.patch` verifies the whole file before creating it. Use a new name under a trusted directory without symlinks. The file mode is `0600`. With `--json` this prints only the verified summary. |
| SDK | Await `client.list_run_patches(namespace, run_id, attempt_id=..., offset=...)` for a page or omit both keywords for the list. Await `client.download_run_patch(namespace, run_id, attempt_id=...)` for a verified `summary` and in-memory `data`. |
| Operating MCP | `kora_patches` takes `namespace`, `run_id` and the optional pair `attempt_id`, `offset`. It never accepts a filesystem path. The recipient must verify the digest over the full decoded file. |
| Console | [Git patches](console.md#downloading-a-team-git-patch) verifies an explicitly selected file before offering the download. |

### Inspect an attempt trace

Start with `kora trace run_ID`. The CLI follows event pages newest first and selects the latest failed attempt. For a successful run or a history without a failed attempt it uses the latest recorded attempt. The automatic text view separates the terminal run status from the selected attempt status and names any failed node without an attempt found during selection. The JSON view preserves the attempt response. If no attempt exists yet, check `kora events run_ID`. Use an explicit `att_` ID to inspect a particular retry or subgraph round. The SDK and MCP always require this ID.

For commands with no model evidence, the text outline replaces empty request and section fields with timing and guidance. The CLI prints the recorded `duration_ms` from a single root `attempt` span. Missing or ambiguous timing stays unknown. The [Console inspector](console.md#inspecting-an-attempt-trace) uses the same conditions. A failed command keeps its failure hint. For other commands, check any saved artifacts for output.

For a Claude Code attempt, the Personal CLI and Console suggest checking sign-in with `claude auth status` on `config_error` or on `harness_error` with unknown dispatch. This is a local troubleshooting step. The latter combination gives no evidence of an authentication failure. Reading the trace preserves the recorded error and never starts a client or repeats a run.

| Interface | Request |
| --- | --- |
| HTTP | `GET /api/v1/namespaces/{ns}/runs/{run}/attempts/{attempt}/trace` with a user bearer token |
| CLI | `kora trace run_ID [--attempt att_ID] [--view VIEW] [--cursor CURSOR] [--limit N] [--max-bytes N] [--namespace NS] [--json]` |
| [Python](../docs/src/content/docs/integrations.md#use-the-async-python-client) | `await client.attempt_trace(namespace, run_id, attempt_id, view="outline", cursor=None, limit=None, max_bytes=None)` |
| Operating MCP | `kora_attempt_trace(namespace, run_id, attempt_id, view="outline", cursor=None, limit=None, max_bytes=None)` |

Use `kora_runs` with `mode="events"` in MCP to find the attempt. The CLI with `--json`, the SDK's `.document` and MCP structured content preserve the HTTP document. All views identify the namespace, run, attempt, node path and kind, step attempt number, subgraph round, status and error class. Clients reject mismatched identities or views with `CLT003`.

| HTTP query `view` | Evidence |
| --- | --- |
| `outline` (default) | Request state, harness and model when known, instruction and schema digests, section availability, optional `validation_diagnosis`, observed spans and counts. Missing observations stay unknown. |
| `prompt` | A UTF-8 `prompt_chunk` of the verified rendered Kora request with byte offset, total size and render profile. When separate inputs exceed the first page's byte budget or 32 nested containers including the root, the page keeps the prompt and returns `resolved_inputs: null` with `resolved_inputs_truncated: true`. A harness may add instructions. |
| `validation` | A bounded [diagnosis](trust.md#attempt-trace-access) with stage, rule, JSON Pointer and safe type or syntax details when known. The schema digest and candidate index can be null. |
| `raw_output` | A UTF-8 chunk of a [captured candidate](attempt-trace.md#selected-events) before validation, with candidate index, byte offset, retained size, masking and truncation flags. |
| `turns` | Selected messages, tool calls, tool results and candidates in sequence order. A long turn can continue on the next page with the same sequence number. |

A sealed request can be `prepared` before dispatch. Only explicit evidence establishes `dispatched`. Other cases can be `unknown` or, in the outline, `unavailable`. The outline distinguishes `present`, `truncated`, `masked`, `unavailable`, `expired` and `missing` sections. The outline recommends validation first when a diagnosis exists, then the first available view among raw output, turns and prompt.

Personal and local Team HTTPS workers [capture worktree attempts](attempt-trace.md). For Personal Git agents, the same views apply to a pinned revision and to `workspace=step.change`. A successful or failed attempt can have a verified prompt, selected turns and pre-validation output. Older attempts, workers without negotiated capture and attempts that stop before the first message can have a prepared prompt alone. Direct reads of uncaptured or missing sections return 404 (`API001`, `trace_unavailable`). Expired sections return 404 with `trace_expired`. Corrupt evidence recorded as present fails with 503 (`API011`).

For `prompt`, `raw_output` and `turns`, pass a non-null `next_cursor` back as `cursor` with the same reader, namespace, run, attempt and view. The opaque cursor also binds the route, evidence digest and position. For example, repeat `kora trace run_ID --attempt att_ID --view turns --limit 5` with `--cursor CURSOR` to continue. Join raw chunks by candidate index. A new candidate starts at offset zero. A page boundary alone does not indicate truncation. A valid continuation returns the same 404 reason as a fresh read if the evidence expires or goes missing. A malformed, tampered or misdirected cursor returns 422 (`API003`). After a server restart, begin again without a cursor. Stop at null. Keep the attempt ID fixed when paging during retries. `max_bytes` accepts 1,024–262,144 bytes (default 65,536). Only `turns` accepts `limit`, 1–50 per page (default 20). Invalid or unknown parameters return 422 (`API003`). The SDK and MCP reject malformed identifiers and selectors locally with `API003`.

Every page requires [result access](trust.md#attempt-trace-access), follows [both retention periods](data.md#attempt-evidence) and sends `Cache-Control: no-store`. The read deadline is five seconds and the response limit is 1 MiB. The hidden mirror under `/console/api/v1` uses the same handler with a live same-origin Console session and the Console's CSRF protections. It rejects `Authorization` headers and stays outside public OpenAPI.

### Inspect run inputs

Use `kora inputs run_ID [--namespace NS] [--json]`, operating MCP `kora_inputs(namespace="default", run_id="run_ID")` or `await client.get_run_inputs("default", "run_ID")`. The public bearer route is `GET /api/v1/namespaces/{ns}/runs/{run}/inputs`. The hidden `/console/api/v1` mirror requires a live same-origin session and rejects Authorization headers. Neither accepts a query or request body. Worker listeners expose neither route.

For any run status, the [reader](../src/kora/api/run_inputs_route.py) checks namespace read access and the run's membership first. Missing or inaccessible namespaces and missing or foreign runs return 404 (`API001`). A Viewer without `transcripts` in that namespace receives 403 (`API005`). Both paths forbid caching and enforce a five-second deadline and a 1 MiB response limit.

On success the response includes `run_id`, `graph`, `graph_version_id`, `graph_version_number`, `truncated` and `params`. The preview contains the complete saved parameter object up to 16 KiB and 32 levels, counting the outer object as level one. An empty object is a complete preview. Above either bound, `truncated` is true and `params` is null. The CLI without `--json` prints the parameters or a truncation notice. Keep a local copy of inputs over 16 KiB or deeper than 32 levels for record-by-record comparisons.

### Compare saved outputs

Use the [Friday report example](evals.md#compare-saved-runs) with any installation that serves saved results. The same [request](../src/kora/models/eval_compare.py) works through four interfaces.

| Interface | Call |
| --- | --- |
| HTTP | `POST /api/v1/namespaces/{ns}/graphs/{graph}/evals/compare` with a user bearer token, `Content-Type: application/json` and no query |
| CLI | `kora eval compare GRAPH [--namespace NS] [--json]` with the request on standard input |
| Python | `await client.compare_evals(namespace, graph, EvalCompareRequest.decode(payload))` with UTF-8 bytes and `EvalCompareRequest` from `kora.models.eval_compare` |
| Operating MCP | `kora_eval_compare` with `namespace`, `graph` and the request object as `comparison` |

The body contains distinct `baseline_version_id` and `candidate_version_id` values (`gv_…`) and 1–8 ordered `cases`. Each case requires `id`, `baseline_run_id`, `candidate_run_id` (both `run_…`) and an `expected` JSON object. Use unique case IDs of 1–64 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit. Use each run once. Keep the request within 64 KiB and each expected object within 16 KiB of compact JSON and 16 levels. Object key order is immaterial. Array order, keys, values and scalar types must match exactly, including booleans versus integers. Integer comparisons preserve all digits.

The [API](../src/kora/api/eval_compare.py) checks current read access (team Viewer) and `transcripts` for the namespace. It verifies the scope of **all** runs before comparing any inputs, binds each to the same graph ID and its requested version and checks canonical full saved parameters within each pair. The input preview and CEL projection cannot establish equality. Only successful runs go through the saved-result reader. The service rechecks the credential and transcript access before returning the report. Responses forbid caching. There is no console or worker operation.

HTTP 200 returns the graph, both versions, ordered cases with the same IDs, `baseline`, `candidate` and `change`, and `counts` for `total`, `baseline_passed`, `candidate_passed`, `fixed`, `regressed`, `still_passing`, `still_failing` and `incomplete`. The CLI with `--json`, Python `.document` and MCP structured content return that document. A completed comparison exits successfully even when cases regress or lack results. No response includes expected values, actual outputs or inputs.

The entire comparison fails on missing or inaccessible references (404), missing transcript access (403), invalid requests or differing pins or parameters (422), or inconsistent saved identity or inputs (500). There is no partial report. The five-second read deadline covers the body and all pairs. Full parameters have an 8 MiB aggregate read limit, each saved result retains its 1 MiB limit and the report is bounded to 8 KiB. A budget refusal returns 409 with `read_budget_exceeded`. The message covers both time and size limits. An operator can compare the same saved runs later if the service was busy, or split a large set into smaller groups. See the [access, limits and client parity tests](../tests/api/test_eval_compare.py).

### Find runs

Use `kora runs --namespace default --graph weekly_report --status succeeded --limit 10 --json`, Python `await client.list_runs("default", graph="weekly_report", status="succeeded", limit=10)` or operating MCP `kora_runs` with `mode="list"` and the same namespace and filters. The existing `mode="events"` requires a run ID.

The [list](../src/kora/models/run_list.py) accepts optional `graph`, `target` and `status` exact matches. Status is `pending`, `running`, `succeeded`, `failed` or `cancelled`. Use `target` alone to find runs across graphs and versions. A target identifier has up to 256 ASCII characters in segments separated by `/` or `:`. Each starts with a letter or digit and may also contain dots, underscores and hyphens. Use only nonsecret identifiers. `since` includes the lower creation time and `until` excludes the upper time. Supply UTC timestamps such as `2026-10-20T12:00:00Z` with up to six fractional digits and either `Z` or `+00:00`. CLI options use the same names with `--`.

An invalid filter returns HTTP 422 (`API003`). The error details give the field in `field_path`, the failed `rule` and a fixed `expected` value. Graph and target identifiers use `invalid_id`, status uses `enum` and both time filters use `invalid_timestamp`. If `since` is equal to or later than `until`, the error identifies `until` with `invalid_interval` and expects `since < until`. Supply each parameter once. Repeated filters use `unsupported_option`. The API rejects unknown parameters and never echoes unknown names or rejected values.

Each page has `items`, `observed_at` and `next_cursor`. Pass a non-null continuation as `cursor` with the same namespace, filters and `limit` (1–100, default 50). Each request takes a fresh snapshot and resumes strictly after the last creation time and run ID in descending order. Each summary gives the graph, pinned version ID, run ID, status, target key and creation, start and finish times. The creation event supplies the initiator's kind and owner. The pinned graph account ID and revision are separate. Missing evidence and unsupported target keys are null. Inputs, credentials, prompts and transcripts are excluded.

The public read requires a bearer token. The hidden `GET /console/api/v1/namespaces/{ns}/runs` mirror requires a same-origin live session and rejects Authorization headers. Both recheck namespace read access (team Viewer) on every page, forbid caching and enforce a five-second read deadline and a 1 MiB response limit. The team worker listener exposes neither route.

### Personal operations

Use the [Personal extension walkthrough](../docs/src/content/docs/extensions.md) for a complete example. Local provisioning uses `kora extensions install gv_ID NODE FILE`, `kora extensions remove gv_ID NODE`, `kora secrets set gv_ID NODE ALIAS` and `kora secrets remove gv_ID NODE ALIAS`. The machine owner supplies a single printable UTF-8 secret on piped stdin, up to 4096 bytes. Private module files are limited to 64 KiB. The HTTP and MCP surfaces never accept local paths or secret values for provisioning.

`kora poll GRAPH gv_ID SENDER` accepts a single trusted `PollItem` on stdin and calls the pinned trigger endpoint. The caller checks the upstream source and advances its cursor after acceptance. The sender and delivery key determine the idempotency key. External senders use the signed webhook endpoint.

Both run mutations require Operator access and recheck live grants under the run lock. The console aliases use the existing session and CSRF checks. A stale or ineligible mutation returns HTTP 409 (`API006`).

| CLI | Operating MCP tool | JSON body after removing namespace and run ID |
| --- | --- | --- |
| `kora runs resolve run_ID --retry --attempt att_ID --revision SHA --json` | `kora_resolve_run` | `{"revision":"SHA","decision":"retry","attempt_id":"att_ID"}` |
| `kora runs signal run_ID release confirmed --json` | `kora_signal_run` | `{"node":"release","event":"confirmed","payload":{"value":42}}` |

Use exactly one of `--retry` and `--fail`. The [resolution](execution.md#resolve-an-interrupted-personal-attempt) request needs the cancellation preview revision. The CLI fetches it once when omitted. The optional attempt ID must match the single interrupted attempt. The response contains `run_id`, `attempt_id`, `decision` and a nullable `next_attempt_id`. For safe replay submit the same decision and revision.

On `API006`, a resolution request with a mismatched revision points to a fresh cancellation preview. Other refusals direct the operator to check for `attempt.recovery_required` in `kora events run_ID` and verify the interrupted attempt and process exit. The event alone cannot establish whether a write reached the receiver. Check external effects before deciding how to proceed.

Signal reads a JSON object of up to 16 KiB from stdin. The response includes `run_id`, `node`, `event` and `wait_id`. Only an open matching subscription can accept delivery. A duplicate of the accepted observation while still open returns the same wait ID. A timeout, a conflicting observation or a completed wait rejects delivery.

`kora actions run_ID --lookup DIGEST --receipt` selects a stored publication receipt. The corresponding HTTP query and `kora_actions` argument are `lookup`. The CLI flag `--receipt` selects JSON output. Result and action reads never contact a publisher.

### Cancel a run

Use a current personal namespace grant or both Viewer and Operator in team mode. Preview and apply require the same access. The operation covers the whole run. It preserves completed work, published artifacts and usage.

| Action | CLI | Operating MCP |
| --- | --- | --- |
| Inspect impact | `kora cancel run_ID --namespace default --preview --json` | `kora_cancel(namespace="default", run_id="run_ID", preview=true)` |
| Confirm that preview | `kora cancel run_ID --namespace default --revision SHA --reason "Superseded" --json` | `kora_cancel(namespace="default", run_id="run_ID", preview=false, revision=SHA, reason="Superseded")` |

The CLI also accepts `kora cancel run_ID` as an explicit request to cancel the current state. It fetches a fresh preview once and submits that revision. Supply `--revision` to bind the action to a previously reviewed preview. MCP defaults to preview and requires the exact revision for apply. The Python client provides `preview_run_cancellation(namespace, run_id, cursor=...)` and `cancel_run(namespace, run_id, CancelRunRequest(revision=..., reason=...))`.

The [preview](../src/kora/models/run_cancellation.py) reports `run_status`, `cancellable`, exact totals for unfinished nodes (`affected_nodes`) and active attempts that would receive a new stop request (`affected_attempts`). It also counts all nonterminal attempts as `outstanding_attempts`, including those already stopping. Each page contains up to 50 identities, ordered by node ID and then attempt ID in separate `node_ids` and `attempt_ids` arrays. Pass `next_cursor` back as the only GET query parameter `cursor`, CLI `--cursor` or MCP `cursor`. A null cursor ends the list. The SHA-256 revision covers the operator, namespace, run, target, pinned graph version, execution state and open waits across all pages. A changed revision invalidates the cursor.

POST accepts a JSON object of at most 16 KiB containing the 64 lowercase hexadecimal digits of `revision` and an optional `reason` of 1–2,048 characters. Kora records the operator, revision and reason in the cancellation event. Keep secrets out of the reason. The API returns 403 for lost permission and 409 (`API006`) for stale or ineligible work. A stale revision or a run, wrapper or attempt deadline reached before commit returns “Preview the run again before cancelling.” Wait for timeout processing before reviewing any remaining work.

If the run has succeeded or failed, POST returns “The run has finished and can no longer be cancelled.” A stale preview cursor for any terminal run returns the same message. Both cancellation conflicts use `API006`, `retryable=false` and empty details.

A successful POST returns `run_id`, `status` and `outstanding_attempts`. A pending run with no nodes settles immediately as `cancelled`. An active run stops scheduling, cancels unfinished nodes and closes open waits. Its logical status becomes `cancelled`. The receipt says `cancellation_requested` while physical attempts still hold capacity. The personal worker checks the grant about once a second while Codex, Pi or a report runs. A stop request interrupts that attempt. The worker reports observed usage and supplies closure evidence before releasing capacity. A request does not guarantee immediate interruption. After uncertain delivery, preview again. Applying again to an already cancelled run returns its current cleanup status without another event or a changed reason. Unverified work remains charged across restarts. See [execution and recovery](execution.md#operator-cancellation).

Both endpoints prohibit caching. The personal console and team OIDC primary expose the same handlers under `/console/api/v1` outside OpenAPI. They require a live same-origin session and reject Authorization headers. POST also checks the exact Origin and session CSRF token. Worker listeners expose neither operation.

### Inspect recorded run cost

Use `GET /api/v1/namespaces/{ns}/runs/{run}/cost`, `kora cost run_ID --namespace default --json` or the operating MCP tool `kora_cost` with `namespace` and `run_id`. Omit `--json` for a readable summary. Like history, this read requires a current personal namespace grant or team Viewer. It accepts no query parameters. The console uses the same handler under `/console/api/v1` with a same-origin session and no Authorization header. The browser route stays outside OpenAPI. Responses forbid caching.

The [response](../src/kora/models/run_cost.py) contains `run_id`, `token_totals`, `cost` and `nodes`. Every level has a [RunCost](data.md#cost-of-one-useful-result) with per-model sums. Step totals combine numeric fan-out indices. Each attempt retains its original path, node and attempt IDs, number, status, cancellation cause and unsettled flag. Read the run total directly. The tree describes the same usage at different levels. It contains no report sources, prompts or output.

`kora cost` includes recorded usage from failed and cancelled attempts. An early read with unsettled attempts and an empty ledger can return `usd_estimate="0"` and `completeness="complete"`. These describe the [usage recorded so far](data.md#cost-of-one-useful-result). Only a set of attempts all still in `created` supports a message that none have started. A worker may already have acted while an attempt remains `claimed`. Check again after the attempts settle.

The [local Codex harness](data.md#cost-of-one-useful-result) reports `completeness=partial` even when `observation_gap_attempts` and `attribution_gap_attempts` are both zero. Kora detected no gaps in those cases, but token snapshots cannot prove they cover the whole turn. Treat the counts as a known subtotal. Pricing is independent of coverage. Subscription-only usage is `not_billable` and has no USD estimate.

A run outside the selected namespace returns 404. Reads have five seconds, 2,048 joined rows and 1 MiB of JSON. An attempt without model rows occupies one row. Exceeding the bounds returns a conflict. Invalid or unsupported legacy accounting data fails the read. The [offline tests](../tests/api/test_run_cost.py) reopen both metadata databases after a failed attempt, successful retry and discarded alternative, compare the clients and revoke access.

### Personal Inbox

When Personal Inbox is mounted, `GET /api/v1/auth/current-session` returns `X-Kora-Personal-Inbox` with the namespace. Use a current Personal namespace grant. Browser sessions use the same paths prefixed by `/console` and require same-origin and CSRF checks for acknowledgement.

| HTTP under `/api/v1/namespaces/{ns}` | Python client | CLI | MCP |
| --- | --- | --- | --- |
| `GET /personal-inbox` | `list_personal_inbox(ns)` | `kora personal-inbox --json` | `kora_personal_inbox(namespace="default")` |
| `POST /personal-inbox/{item}/ack` | `ack_personal_inbox(ns, item)` | `kora personal-inbox ack pinb_ID --json` | `kora_personal_inbox(namespace="default", mode="ack", item="pinb_ID")` |

The [list](../src/kora/models/personal_inbox.py) returns `items` in descending item ID order and a nullable `next_cursor`. Pass `status` (`all`, `unread`, `read`), `limit` (1–100, default 50) and `cursor` as query fields, SDK or MCP arguments, or CLI options. Keep namespace, status and limit unchanged between pages. Each item includes its `pinb_` ID, run and node IDs, step, kind, title, summary, destination, external reference, publication state, notification details, read state and timestamps. Acknowledgement accepts an empty body or `{}` with or without a JSON content type and returns the item with the original acknowledgement time on repeat.

The action and inbox distinguish confirmed publication from notification progress. `none` means no comment was queued. `pending` awaits dispatch, `requested` records a delivery attempt and `failed` permits a comment retry. `delivered` confirms the GitHub comment only. Acknowledging an item has no effect on either publication or delivery.

## Inspect external actions

Use `GET /api/v1/namespaces/{ns}/runs/{run}/actions`, `KoraClient.list_run_actions(namespace, run_id, limit=..., cursor=...)`, `kora actions run_ID [--namespace NS] [--limit N] [--cursor C] [--json]` or the operating MCP tool `kora_actions` with `namespace`, `run_id` and optional `limit` and `cursor`. Reading a page never contacts the provider or initiates publication.

A current namespace read grant or team Viewer role is required. A run outside the selected namespace returns 404. The hidden `GET /console/api/v1/namespaces/{ns}/runs/{run}/actions` route requires a same-origin request and a live console session. It rejects Authorization headers and stays outside OpenAPI. Both paths return `Cache-Control: no-store`. The team worker listener exposes neither path.

The [page](../src/kora/models/action_status.py) includes `run_id`, `observed_at`, `items` and `next_cursor`. Each read has five seconds and 1 MiB of JSON. Request 1–100 items (default 100) in ascending action key order. Draft actions use the approval ID. Custom publishers use the unprefixed node instance ID. Continue with the returned cursor, same namespace, run and page size. Each page uses a fresh snapshot. Start again at the first page to refresh earlier actions.

[Custom publishers](custom-publishers.md) return one receipt per reserved node. The action kind is `github`, `github_issue`, `gitlab`, `confluence`, `telegram` or `dry_run`. The receipt includes the logical destination and artifact and intent digests. Personal direct publications, simulations and explicitly informational Telegram messages omit the approval ID. Only VCS results confirm a draft. The status is `created`, `reconciled`, `refused` or `unknown`. An unknown outcome never permits a retry of the write.

Each resolved, approved commit binding for the original dispatcher has one `draft_change_request` item, including on stopped runs. The item identifies the approval, node instance, step path, bound commit, last observed head and time of observation. `pending_dispatch` means the approval has no recorded dispatch outcome. Its timestamp and head come from the approval. Older approvals may lack dispatch evidence even if a draft exists. A pending or invalidated approval remains in the bound Inbox. Approval forms, comments, transcripts, credentials and provider response bodies are excluded.

The [dispatcher](../src/kora/engine/draft_change_request.py) records the latest outcome in the optional `draft_action` field of the resolved wait observation. The original approval and its revision remain intact. `created` means the provider acknowledged creation, `observed` means it reported a matching draft, and `reconciled` means historical lookup confirmed it after an uncertain create. All three require an open draft on the approved commit. The repository ID (`external_id`) and PR `number` identify the change. Only a validated HTTPS GitHub pull link matching that number can appear as `url`.

For a [Team repair](execution.md#publishing-after-review), compare `kora actions run_ID --namespace default --json` with the approved item. Require the same approval, repository ID, bound and observed SHA, a PR number and `confirmed_draft: true`. A matching `created` or `reconciled` result applies only to the reviewed mode. Simulation omits the GitHub link. The server builds the link for GitHub from the pinned owner and repository and confirmed number. Reading actions never retries a write. The retry rules below describe the general dispatcher.

A `refused` dispatch has `confirmed_draft: false` and a bounded reason such as `candidate_moved`. Confirmation is null while pending or `unknown`. Only an active run can start a create. A retry can start one only when the recorded evidence establishes a failure before creation. Inconsistent observations block dispatch.

Before calling create, the dispatcher commits an `unknown` marker under the run lock. While the creator is outstanding, another caller leaves it unknown because historical results may describe an older PR. Cancellation during the marker commit waits for the write and releases only the marker that caller successfully recorded. Cancellation during the final save waits for the outcome to persist. If the process dies with an outstanding marker, the status stays unknown. Historical lookup alone cannot distinguish that attempt from an older PR. Once a possible create has returned without confirmation, retries can only use historical lookup for the same intent, even after the run stops. No provider call holds a database transaction. The [SQL exercise](../tests/e2e/test_flagship_sql_orders.py) reopens the database before and after reconciliation and checks that the provider received a single create request.

### Inspect artifacts and lineage

Use the separate read operations for published artifact metadata, bounded JSON previews and lineage edges. For each operation, the CLI with `--json` and the MCP tool return the same document as the HTTP API. The [parity test](../tests/client/test_artifacts.py) compares the three using a run with two linked artifacts.

The [personal service](../src/kora/standalone/personal_service.py) and [offline team service](../src/kora/standalone/team_service.py) mount these routes.

All three endpoints forbid caching, recheck current namespace grants on every request and enforce a five-second deadline and a 1 MiB response ceiling. Unbound, unpublished or cross-namespace identifiers return 404.

| HTTP under `/api/v1/namespaces/{ns}` | CLI | Operating MCP | Access and bounds |
| --- | --- | --- | --- |
| `GET /runs/{run}/artifacts` | `kora artifacts run_ID [--namespace NS] [--limit N] [--cursor C] [--json]` | `kora_artifacts` (`namespace`, `run_id`, optional `limit`, `cursor`) | Requires read access (Viewer in team mode). `limit` 1–100 (default 100), scoped keyset cursor in ascending artifact ID order. Metadata only. |
| `GET /artifacts/{art}` | `kora artifact art_ID [--namespace NS] [--json]` | `kora_artifact` (`namespace`, `artifact_id`) | Requires read access and accepts no query parameters. Each of `validation_result`, `digest_selection` and the JSON preview has a 16 KiB limit and maximum depth of 32. Viewing the preview requires result (`transcripts`) access. |
| `GET /artifacts/{art}/lineage` | `kora lineage art_ID --direction upstream\|downstream [--namespace NS] [--limit N] [--cursor C] [--json]` | `kora_lineage` (`namespace`, `artifact_id`, `direction`, optional `limit`, `cursor`) | Requires read access. `direction` is required (`upstream` or `downstream`). `limit` 1–100 (default 100), scoped keyset cursor in ascending `(input_name, peer_artifact_id)` order. Returns edges only when both anchor and peer are published in the requested namespace. |

Artifact summaries, details and the peer summary on each lineage edge include the producer’s optional `node_path`. The path uses the same bounds as a run event and is null when unavailable or invalid. It identifies a node in the artifact’s own run. The CLI and console show the step path alongside the node instance ID when available. Both MCP output formats preserve the path.

Newly published `StructuredOutput` summaries and reports can include a complete inline preview. A published summary remains inspectable if a later step fails. At the payload deadline, the detail, list and lineage readers report `expired` for that payload and suppress both inline and derived previews. Each artifact follows its own producer run’s saved policy. Metadata and cost remain available to authorized readers. When publication omits an over-limit value, there is no preview source. Truncation indicates that an existing source exceeded the read limits.

Artifact detail always includes all four preview fields. Interpret the flags and source together, since a complete JSON value can itself be `null`.

| Preview state | `preview_redacted` | `preview_truncated` | `preview_source` | `preview` |
| --- | --- | --- | --- | --- |
| No result access | `true` | `false` | `null` | `null` |
| No source | `false` | `false` | `null` | `null` |
| Over the preview limit | `false` | `true` | `inline` or `derived_payload` | `null` |
| Complete | `false` | `false` | `inline` or `derived_payload` | JSON value |

The console mirrors each configured reader under `/console/api/v1/namespaces/{ns}` using the same database, handlers, limits and cursor scope. These GET routes stay outside OpenAPI, require a same-origin request with a live session and reject any `Authorization` header. The public routes require a bearer token. When all three readers are mounted, both console documents include `<meta name="kora-artifacts" content="enabled" />`. This internal hint describes route availability only. Each request checks current access.

With OIDC enabled, `kora serve-team` mounts both sets of artifact routes on the user-facing primary listener. Dedicated worker listeners and the worker-only primary expose neither set. Large payload downloads remain deferred.

### Review a team result

The [Inbox handler](../src/kora/api/inbox.py) is available in the team service. Use your own team credential with Viewer, transcripts and approve in the same namespace. The browser uses the corresponding same-origin paths prefixed with `/console`, a live session and CSRF protection for submission.

| CLI | Operating MCP | Response |
| --- | --- | --- |
| `kora inbox --namespace default --json` | `kora_inbox(namespace="default")` | Up to 25 items in ID order. Pass `next_cursor` as `--cursor` or `cursor` to continue, including after an empty page |
| `kora inbox ID --namespace default --json` | `kora_inbox(namespace="default", item=ID)` | The question, revision, saved step result and cost snapshot. The result's success describes the agent step while the run waits |
| `kora respond ID --namespace default --revision SHA --decision approve --comments "Checked" --json` | `kora_respond(namespace="default", item=ID, revision=SHA, decision="approve", comments="Checked")` | Item ID, decision and terminal run status |

The same operations support [checked review](../examples/checked-review/README.md). Use `await client.inbox(ns, item)` in Python. A version 3 item includes the proof binding. Only its detail returns `evidence` with the exact message, match, positions, source paths, input digest and proof. The saved output contains the topic and quote. Positions are a zero-based half-open range of Unicode code points in the original message. Version 1 items and their revisions stay unchanged.

The CLI and MCP check that [question IDs](../tests/client/test_inbox_pages.py) increase strictly after the requested cursor. A non-null `next_cursor` must advance and cover every visible ID. It can pass the last visible question when later questions have expired. An inconsistent page returns `CLT003`.

The CLI and MCP check the requested item ID and recompute the revision from the returned item. They match the result's run, graph version, attempt and agent step to that item. They compare the canonical output and cost snapshot with the digests in the item. [Mismatched evidence](../tests/team_authorization/test_inbox_identity.py) returns `CLT003` before either client presents it for review.

Read the evidence and obtain the person's decision before responding. Send a JSON object with the exact `revision`, `decision` (`approve` or `reject`) and optional `comments` of at most 2,048 characters. The request limit is 16 KiB and responses are bounded at 2 MiB. Changed evidence, expiry and duplicate answers return HTTP 409 with `API006`. Verify the run before acting again after an interrupted submission. See [approval binding](trust.md#approving-the-actual-result).

### Review a commit-bound approval

On an OIDC-enabled `kora serve-team` installation, ask the operator to [configure trusted local repositories](architecture.md#opting-in-to-commit-reviews) to enable **Commit reviews**. The queue is off by default. It handles existing trusted waits, including those created by the [local repair setting](architecture.md#preparing-a-verified-local-change). Reviewers cannot submit a repository URL, branch, commit or checks through this interface.

Commit-bound approvals (with `bound_commit_sha` and optional `gate_digests`) use the separate v2 Inbox surface under `/api/v1/namespaces/{ns}/inbox/bound` so unbound v1 team Inbox responses remain unchanged. Team reviewers need Viewer, `approve` and `transcripts` together in the configured namespace. Kora checks live membership and the run's pinned graph account. The list checks the account before pagination so a superseded binding cannot hide a current review. Direct access to a superseded review remains forbidden. Compare the repository, branch, base commit, candidate commit and saved check digests with the run evidence. An empty `bound_digests` object means the wait has no gates.

| HTTP | CLI | Operating MCP | Response |
| --- | --- | --- | --- |
| `GET /api/v1/namespaces/{ns}/inbox/bound` | `kora bound-inbox --namespace default [--status pending\|approved\|rejected\|expired\|invalidated\|all] [--cursor ID] --json` | `kora_bound_inbox(namespace="default", status=..., cursor=...)` | Up to 25 commit-bound approvals in ID order (`pending` by default) |
| `GET /api/v1/namespaces/{ns}/inbox/bound/{item}` | `kora bound-inbox ID --namespace default --json` | `kora_bound_inbox(namespace="default", item=ID)` | Approval item, canonical `revision`, `cost`, `observed_head_sha`, `target_ref` and any invalidation `error` (`error_class` and `reason`) |
| `POST /api/v1/namespaces/{ns}/inbox/bound/{item}/respond` | `kora bound-respond ID --namespace default --revision SHA --decision approve\|reject [--comments TEXT] --json` | `kora_bound_respond(namespace="default", item=ID, revision=SHA, decision="approve", comments=...)` | Approval ID, `decision`, terminal approval `status`, `node_status`, `bound_commit_sha` and `observed_head_sha` |

The CLI and MCP clients check the requested status and ID order of each page. They verify the item ID and revision of each review, compare the target commit with the bound commit and check the cost snapshot against its digest. A pending review can have a null `observed_head_sha` before the first observation. The CLI and MCP still accept null in [legacy response receipts](../tests/client/test_bound_reviews.py). Each new approval or rejection requires a fresh head equal to the bound commit and returns that SHA.

A team application that mounts the bound Inbox adds `<meta name="kora-bound-inbox" content="enabled" />` to console pages independently of the v1 `X-Kora-Inbox` hint. The hidden paths prefix the table above with `/console`. Reads require a live same-origin session with Viewer, transcripts and approve together. All three paths reject `Authorization`. The console mounts POST only with a `ReadsHeads` reader and its context. Submission requires the exact Origin and matching CSRF cookie, header and session secret. Kora rechecks the reviewer under lock and guards the session through commit. Direct OIDC sessions retain their audit ID. CLI-link sessions also require a live token.

The revision binds the full reviewed `target_ref`. Refresh the review if the target changes, even when the new destination points at the same commit. Submit only the displayed `revision`, a `decision` and optional `comments`. For a current request, `POST .../respond` reads the allowlisted local branch head outside database transactions. Under the run lock Kora rechecks the target, reviewed evidence, revision and authorization before recording a decision. A moved head (`candidate_moved`) or missing reference (`artifact_invalid` / `vcs_ref_missing`) durably sets `approval_request.status = "invalidated"`, cancels the wait, fails the waiting node, marks the run for scheduling and returns HTTP 409 (`API006`). A missing reader or unavailable repository returns HTTP 503 (`API011`) on a mounted response route. The request stays pending and can be retried after recovery. Missing or inconsistent evidence blocks the decision. A stale revision or repeated answer returns HTTP 409. The response records only the decision. Approval of a repair with an explicit destination also authorizes the scheduler to [request a draft](execution.md#publishing-after-review). The request limit is 16 KiB, response limit is 2 MiB and responses send `Cache-Control: no-store`.

### Open a saved run on a personal Mac

The [personal Mac service](verification.md#create-a-personal-graph-through-mcp) enables the console by default when you start `kora api` with `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX` or `KORA_PERSONAL_PI` and no TLS or webhook settings. Loopback HTTP needs no certificate. Set `KORA_API_CONSOLE=0` at startup to serve only the API.

If the selected native executable path points to a symlink, startup reports `executable_symlink` with a `realpath` hint in the structured event and on stderr. Pass the resolved path to the executable.

In the operator terminal, keep the private `KORA_TOKEN` from the first start. If you ran the [feedback graph](verification.md#run-the-feedback-graph-on-a-mac), restart the service in its state directory and load the token from its credentials file. Use the port reported by `api.serving_bound`, including when you started with `--port 0`. For the default port, run the following commands.

```sh
export KORA_URL=http://127.0.0.1:8000 KORA_NAMESPACE=default
"$base/app/bin/kora" open
```

Use `"$base/app/bin/kora" open run_ID` to go directly to a saved run. The CLI sends the bearer token to `POST /api/v1/auth/login-links` and passes a [single-use link](trust.md#namespace-roles) on that exact origin to the browser. HTTP requires the literal address `127.0.0.1` and an explicit port. Leave `KORA_CA_BUNDLE` unset. Avoid port 80 because browsers omit the default port from the origin.

Safari can omit `Sec-Fetch-User` when macOS opens the link. Kora accepts that omission only on personal loopback HTTP with the exact [navigation headers](trust.md#namespace-roles) for a direct document load. A present value must be `?1`. Personal and team HTTPS links always require `Sec-Fetch-User: ?1`. Kora refuses requests with `Purpose` or `Sec-Purpose`.

For HTTPS, restart in the same state directory with a browser-trusted certificate for `127.0.0.1`, its matching private key and a fixed port. Setting any TLS variable or `KORA_API_WEBHOOK_SECRETS` requires the complete HTTPS configuration below. Kora refuses incomplete settings without falling back to HTTP.

```sh
KORA_PERSONAL_CODEX="$codex" KORA_API_CONSOLE=1 \
  KORA_API_HTTPS_ORIGIN=https://127.0.0.1:8000 \
  KORA_API_TLS_CERT_FILE=/path/to/cert.pem KORA_API_TLS_KEY_FILE=/path/to/key.pem \
  "$base/app/bin/kora" api --port 8000
```

In the CLI terminal keep the existing `KORA_TOKEN` and `KORA_NAMESPACE`, set `KORA_URL=https://127.0.0.1:8000` and run `"$base/app/bin/kora" open run_ID`. If needed, set `KORA_CA_BUNDLE` to the issuing CA file for the CLI. The browser verifies the certificate independently.

By default `kora open` invokes a fixed system opener, `/usr/bin/open` on macOS or `/usr/bin/xdg-open` on Linux. Kora ignores `BROWSER`. An explicit `--browser` takes precedence over `KORA_BROWSER`. Accept one trusted macOS application name, Linux executable name on absolute PATH entries or absolute path. Pass arguments directly without a shell. Only `--no-open` skips launch and writes the private single-use link to stdout. Diagnostics never include the link.

## Notifications

A namespace can subscribe to approval requests, invalidations, expirations, run failures and requests for intervention (ADR-0025). Record a delivery for each matching subscription in the event transaction. Deliver at least once by signed JSON webhook or one-way Slack or Telegram message. Link to the console and any change request. Exclude secrets, transcripts and artifact content. Notifications carry no approval authority.

## Changing an operation

Keep the request and response models, [API registration](../src/kora/api/application.py), client, CLI, MCP, affected console views and [parity tests](../tests/api/test_parity.py) together. Regenerate affected clients through the existing tooling. Check both success and refusal through each public surface. Internal worker operations remain service operations.

Each [operating MCP registration](../src/kora/mcp/operating.py) pairs a schema with its handler. The CLI and MCP share [trigger inputs](../src/kora/client/operations.py) and the command models for schedules, webhooks and team administration. The [registration test](../tests/client/test_operation_registration.py) compares those Typer commands with `tools/list`. The [trigger test](../tests/client/test_trigger_parity.py) sends every optional start argument through HTTP, CLI and MCP and checks the receipt, saved inputs and effects of replay and refusal.

See [manual-trigger tests](../tests/api/test_trigger_route.py), [start receipts](../src/kora/engine/start_replay.py), [event queries](../src/kora/api/run_event_query.py) and [console session handling](../src/kora/api/console_sessions.py).

## Team server and decoupled worker

`kora serve-team` runs the TLS-protected team control plane. It requires `KORA_DATABASE_URL`, `KORA_TEAM_STORAGE_DIR` (plus optional version-pinned `KORA_TEAM_S3_*` settings when `kora[s3]` is installed), `KORA_TEAM_HTTPS_ORIGIN`, `KORA_TEAM_TLS_CERT_FILE`, and `KORA_TEAM_TLS_KEY_FILE`. It binds strictly to an IPv4 literal host (default `127.0.0.1`), enforces TLS 1.2+ with no silent HTTP fallback, verifies the database is migrated to head with team authorization tables and no personal authority, resolves the configured namespace (`--namespace` or `KORA_TEAM_NAMESPACE`), and reads the optional `KORA_TEAM_INSTANCE_ADMIN` allowlist. With OIDC (`KORA_TEAM_OIDC_*`), the primary listener serves user, console, unbound Inbox and team admin routes. Choose `--worker-port` or `KORA_TEAM_WORKER_PORT` to expose a dedicated worker listener. Without OIDC, worker routes use the primary listener even if a worker port is set.

To add the [commit-bound Inbox](#review-a-commit-bound-approval) on the primary OIDC listener, set `KORA_TEAM_REVIEW_REPOSITORIES` on the server to a JSON map such as `{"orders":"/srv/reviews/orders.git"}`. The [operator setup](architecture.md#opting-in-to-commit-reviews) requires trusted local bare repositories with read-only access except for the dedicated repair copy. Leave it unset to keep only the unbound Inbox. Invalid settings refuse startup. Worker listeners expose neither queue. This setting changes no graph or worker admission rules.

With the separate `KORA_TEAM_REPAIR` setting, an Operator uses the existing [pinned trigger](../examples/flaky-test/VERIFIER.md#prepare-a-commit-for-inbox) and explicit idempotency key. A missing pin, different key or unconfirmed failure refuses the start. A different account with Viewer, transcripts and approve reviews the one-hour request through the usual v2 routes, CLI or MCP. The form contains the question, diff, baseline failure and candidate report. A changed branch or cancellation before approval blocks the decision. Rejection or expiry fails the run.

With [`KORA_TEAM_REPAIR_PUBLISHER`](architecture.md#publishing-an-approved-repair), the server adds `destination` to this form. Verify the mode, owner, repository, base branch and all four IDs before choosing **Approve simulation** or **Approve draft PR**. Without a destination, **Approve commit** authorizes only local review. The same revision and decision fields apply to all three. The client cannot supply a destination or invoke publication directly.

The worker listener provides registration, heartbeat and usage routes. Claims and worker-agent routes require a worker binding. The local server prepares the canonical request from graph and artifact records. A binding needs `KORA_TEAM_WORKER_ID`, `KORA_TEAM_WORKER_INCARNATION_ID` and `KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID`. The listener port alone does not configure a binding. With OIDC and a local worker binding, the primary listener also mounts worker-agent routes, even when a dedicated port is set. The internal Docker composition requires a dedicated worker port with OIDC and keeps worker-agent operations and `GET /api/v1/attempts/{attempt_id}/grants` on the authenticated worker listener. Those routes use the [service-token authenticator](trust.md#decoupled-team-server-and-http-worker-boundary).

`WorkerAgentHttpRoute` registers `POST /api/v1/worker-agent/attempts/{attempt_id}/seal` and `POST /api/v1/worker-agent/attempts/{attempt_id}/complete` through [`routes.py`](../src/kora/api/routes.py) and [`application.py`](../src/kora/api/application.py). Unknown paths and disallowed methods return canonical `ApiErrorEnvelope` 404/405 responses. Local bindings also expose `POST /api/v1/worker-agent/attempts/{attempt_id}/inputs` for bounded input projections. The worker posts its grant identity and, before agent dispatch, the sealed request digest. The endpoint returns only the installation, layout, references and values needed by that claim. Completion accepts exactly one of an agent result, a built-in command result or an error. These authenticated service operations remain outside public CLI/MCP OpenAPI parity checks.

`kora worker` validates decoupled HTTPS worker settings (`KORA_URL` with `https://`, `KORA_WORKER_TOKEN`, `KORA_WORKER_ID`, `KORA_WORKER_EXECUTION_DOMAIN_ID`, `KORA_WORKER_INCARNATION_ID`, `KORA_WORKER_RUNTIME`, and `KORA_CA_BUNDLE`) and rejects any database or S3/AWS credential variables (`KORA_DATABASE_URL`, `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`) in its environment. The underlying [`TeamHttpWorkerLoop`](../src/kora/standalone/team_http_worker_loop.py) registers, claims, heartbeats, reports usage, seals, and completes exclusively over verified HTTPS via `KoraClient` and `TeamHttpWorkerClient`.

Select `--runtime local` for the built-in worker. Match `KORA_WORKER_HARNESS` to `KORA_TEAM_WORKER_HARNESS` (`codex` by default, `pi` or `claude`). Use a private absolute `KORA_WORKER_STATE_DIR` for the registry, defaulting to `~/.kora-team-worker`. Agent execution requires a [worker-only provisioned directory](../deploy/team-server/README.md#run-agents) in `KORA_WORKER_AGENT_DIR`. All three harnesses use a fresh per-attempt profile and a dedicated team API key. The flag `--claude` selects Claude Code and conflicts with a different explicit worker harness. When the harness is unset, `KORA_PERSONAL_CLAUDE` selects Claude Code by absolute path. `KORA_WORKER_EXECUTABLE` overrides the selected executable by absolute path. Always check it against `<harness>.sha256` in the agent directory. The worker retains patches next to the private worktrees.

Set `KORA_TEAM_REPOSITORIES` to a JSON object such as `{"orders":{"rev":"0123456789abcdef0123456789abcdef01234567","mcp":false}}` on the server and add the absolute `path` on the worker. Both also accept `KORA_REPOSITORIES` when the Team variable is absent. MCP requires both a project grant and a request. Only the worker reads the checkout. Optional owner configuration in the agent directory uses `mcp.toml` for Codex and `mcp.json` for Pi or Claude Code. Claude Code requires this private file when MCP is requested. Set `KORA_TEAM_WEBHOOK_SECRETS` to the private webhook key directory on an OIDC-enabled server to mount signed webhooks on the primary listener.

For Claude Code, Codex or Pi [Docker worker qualification](architecture.md#opting-in-to-a-docker-worker), select `--runtime docker`, supply `--docker-config /absolute/path/worker.json` and set `KORA_TEAM_DOCKER_CONFIG` to the server's copy. For Claude Code, set `harness` to `claude` in both copies and set `KORA_TEAM_WORKER_HARNESS=claude` on the server. The optional worker flag `--claude` requires this selection in the Docker file. A mismatched binding or invalid Docker configuration refuses startup. The [Linux Docker check](verification.md#docker-team-execution-on-linux) exercises native sessions through saved result reads.

The Docker worker compares the worker incarnation with `runtime.incarnation_id` in the Docker configuration. If the worker incarnation is unset or differs, startup still reports `worker_runtime_unavailable`. The structured `team_worker_http.refused` diagnostic names `runtime.incarnation_id` in `mismatch` and omits both values.

Container and Compose deployment assets for the decoupled stack live in [`deploy/team-server/`](../deploy/team-server/README.md).

## Personal rotation and state

Use authenticated GET requests under `/api/v1/namespaces/{ns}/graphs/{graph}`. The `/rotation` response includes the graph, ordered targets, current and next target IDs, last automatic run ID, selection count and update time. The `/state` response lists the 100 most recently updated keys, their last run IDs and timestamps, and `has_more`. Both require namespace result access. No mutation endpoint is exposed.

| HTTP suffix | KoraClient | CLI | Operating MCP |
| --- | --- | --- | --- |
| `/rotation` | `get_rotation` | `rotation show` | `kora_rotation_show` |
| `/state` | `get_graph_state` | `state show` | `kora_state_show` |

Manual starts accept `rotation_target_id` or `--rotation-target`. The selector participates in receipt identity. Personal preflight checks installed executables, declared local files, required MCP entries and direct publisher bindings offline. It leaves runtime authentication, media decoding and remote permissions unverified.

Personal startup forwards `KORA_MEDIA_ROOT`. Set an absolute path outside Git or use the service's media directory. [Video inputs](graph.md#personal-video-inputs) use the same graph deployment and preflight APIs. Preflight checks local paths, the selected harness and the service PATH for both decoders in frames mode. For native mode it checks provider support, literal file extensions and explicit feature restrictions locally. Paths from inputs are checked after resolution. Only the attempt can verify the installed connector, effective permissions and tool results. A failed capability check returns `IR028`. Runtime diagnostics identify media input, provider or delivery failures without including paths or provider output.
