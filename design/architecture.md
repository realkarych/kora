# Architecture and stack

## Processes

The API, scheduler and worker describe roles. In the current checkout there is no standalone `src/kora/worker` package. Follow the [embedded worker](../src/kora/standalone/_embedded_worker.py), [claim endpoint](../src/kora/api/worker_claims_route.py) and [engine](../src/kora/engine/) to inspect the existing boundary.

The [recorded support classifier](../src/kora/standalone/recorded_topics.py) is a trusted offline team composition. Only an explicitly protected team application with a recorded Codex worker registers the [decision API](../src/kora/api/evaluations.py). The API owns eligibility and selection. [Typed database operations](../src/kora/db/evaluations.py) and the existing engine own SQL, admission and cancellation. No request can select a worker profile or bypass trial isolation.

Kora schedules work from the stored graph and run state. A run can continue after the client that started it disconnects.

| Owner | Owns | Does not decide |
| --- | --- | --- |
| [API](../src/kora/api/) | Authentication, input validation, durable requests, projections, worker operations | Whether an agent's claims count as evidence |
| [Scheduler](../src/kora/scheduler/) | Bounded passes over ready work, waits, admission, timeouts and recovery | How to launch a vendor process |
| [Engine](../src/kora/engine/) | Transitions, attempt ownership, capacity and acceptance of results | HTTP presentation or UI state |
| Worker and [runner](../src/kora/runner/) | Execution under a grant, with one supervisor responsible for the attempt lifecycle | Graph-wide state transitions |
| [Providers](../src/kora/plugins/) | Integration with a particular runtime, harness, store or code host | Permission to expand the caller's authority |

ADR-0001 and ADR-0003 separate the API, scheduler and workers. Local composition can host several roles together. The metadata database coordinates scheduling and API transitions. All workers, including the embedded worker, obtain work and report results through the HTTP API. They have no direct access to the control-plane database.

A **runtime** decides where an attempt executes. A **harness** runs an agent session and exposes its tools. The agent decides how to carry out the task within its permissions. A **runner** supervises an attempt in its execution environment. Choosing Codex does not determine whether that environment is a laptop or a remote job.

## Deployment choices

| Use | Target arrangement | State to protect |
| --- | --- | --- |
| Individual | macOS or Linux, SQLite, local artifact storage and local execution | Database, artifact root, control registry and recovery journal |
| Small team | Docker Compose, PostgreSQL, S3-compatible storage and Docker workers | Shared metadata, object versions, service identities and worker grants |
| Existing infrastructure | A runtime adapter submits jobs over the organization's API | Stable job identity, lookup, cancellation and proof of termination |

These are deployment targets. The [binary distribution](releases.md) supports macOS and glibc Linux on arm64 and x86_64. Personal execution uses a trusted local CLI on macOS or Linux. Editable installations without console assets can run the API alone. Check [installed provider declarations](../pyproject.toml) separately. A source module or test fixture alone does not make a backend selectable in an installation. [Standalone composition](../src/kora/standalone/) owns the local wiring.

The [isolated Compose check](verification.md#isolated-team-storage-on-linux) runs a Linux wheel against separate PostgreSQL and RustFS containers on an internal network. The test supplies a storage composition to the team service. Publication still passes through local staging and its provider checks. The test copies the verified bytes to versioned S3 objects and persists their references in PostgreSQL. Later reads use those references without access to the original staging volume. The [object adapter](data.md#versioned-s3-object-checks) remains unavailable for ordinary installation selection.

The decoupled team server composition root ([`team_server.py`](../src/kora/standalone/team_server.py)) pairs with [`team_storage.py`](../src/kora/standalone/team_storage.py) and [`team_http_worker_loop.py`](../src/kora/standalone/team_http_worker_loop.py) behind the `kora serve-team` and `kora worker` CLI commands. `serve-team` owns the metadata database connection, TLS 1.2+ listener, server-side staging and optional version-pinned S3 object storage (`S3AgentArtifacts`), optional OIDC sign-in, `KORA_TEAM_INSTANCE_ADMIN` allowlist, and the single `TeamExecution` binding shared across `GraphServices`, the scheduler, and `WorkerAgentHttpRoute`. `kora worker` authenticates with `KORA_WORKER_TOKEN` and communicates strictly over verified HTTPS via `KoraClient` and `TeamHttpWorkerClient`, with no database or S3 credentials.

The [Docker lifecycle probe](verification.md#docker-supervisor-restart-on-linux) recovers one running fixture after its host supervisor dies. A trusted test process retains the original container ID and attempt identity. A fresh supervisor checks both before cancellation. A separate [team execution check](verification.md#docker-team-execution-on-linux) uses real worker grants, a durable host registry and native Claude Code, Codex and Pi sessions in Docker.

Concurrent [SQLite upgrades](../src/kora/db/migrations/__init__.py) of one absolute path on the same event loop take turns from the first catalog check through connection close. Waiting uses the SQLite busy timeout. Native database locks still govern other loops and processes.

### Opting in to commit reviews

On an OIDC-enabled team server, leave `KORA_TEAM_REVIEW_REPOSITORIES` unset for the default unbound Inbox only. To add **Commit reviews** for the configured namespace, install Git 2.43 or newer on the server's trusted `PATH` (and `prlimit` on Linux). Give the server read-only access to trusted local bare repositories. For example, with the [usual TLS, database, storage and OIDC settings](interfaces.md#team-server-and-decoupled-worker) already set, start the server with

```sh
export KORA_TEAM_REVIEW_REPOSITORIES='{"orders":"/srv/reviews/orders.git","core/app":"/srv/reviews/app.git"}'
kora serve-team
```

Keys must exactly match the saved `VcsRef.repo`. Use 1 to 64 unique names in a JSON object of at most 65,536 UTF-8 bytes. Names have at most 255 ASCII characters. Each slash-separated segment starts with a letter or digit and can also contain dots, underscores and hyphens. Values are canonical absolute paths to existing bare repositories, with no symlinks, traversal, URLs or worktrees. Paths must be printable and cannot end in `/*`. A different account may maintain the repository. The server needs read access and a private temporary directory whose resolved path contains no colon. A malformed mapping, unusable repository, invalid temporary directory or missing Git tool refuses startup with `invalid_review_repositories`. Without OIDC, the opt-in fails with `review_requires_oidc`. Restart to change the mapping.

The [server](../src/kora/standalone/team_server.py) mounts the existing [v2 Inbox](interfaces.md#review-a-commit-bound-approval) and its console adapters only on the user-facing listener. The browser discovers the queue through the existing page marker. The [read-only Git provider](../src/kora/plugins/vcs/git/provider.py) shares the branch lookup used by `GitVcs.head_sha`. It needs no worker binding. Keep each repository current outside Kora. Only its local branch head is checked, at decision time. See the [trust requirements](trust.md#approving-the-actual-result) and [verification steps](verification.md#team-inbox-in-chromium).

This option serves existing, trusted commit-bound waits. It adds no way to submit Git candidates, insert checks, run unsupported graphs, publish a branch, dispatch a change request or open a pull request. A server without an upstream producer of these waits has an empty queue.

### Preparing a verified local change

A separate opt-in adds one producer of commit reviews. The [setup example](../examples/flaky-test/VERIFIER.md#prepare-a-commit-for-inbox) uses a synthetic checkout failure. It needs Team OIDC, an enabled graph account, a separately bound [Docker Codex worker](#opting-in-to-a-docker-worker), a trusted checker and a dedicated writable bare repository. Leave `KORA_TEAM_REPAIR` unset to keep the repository mapping read-only. Setting the mapping alone cannot grant write access.

An administrator sets `KORA_TEAM_REPAIR` on the server to one JSON object of at most 16 KiB. All six fields below are required. The optional `intake` binding is described under [label admission](#receiving-a-checkout-repair-request). Unknown or repeated keys, a missing repository mapping and incompatible worker settings refuse startup.

| Field | Binding |
| --- | --- |
| `graph_version` | The exact published `gv_` ID of one agent followed by an Inbox step |
| `repo` | A single key in `KORA_TEAM_REVIEW_REPOSITORIES`. Grant the server write access to this dedicated copy only |
| `base_commit`, `path` | A full lowercase Git object ID and one regular text file relative to that commit |
| `check_socket`, `check_sha256` | A private local Unix socket and the lowercase SHA-256 of the approved checker and its inputs |

Run one server for this binding. Protect the repository, checker, socket directory, accounts and machine from agents. Drain earlier jobs and their reviews before changing these settings. A changed checker, base or file requires a new binding. Restart the server after replacing a socket. The worker and model receive no repository grant from this setting.

### Receiving a checkout repair request

An administrator can replace the manual start for that version with one signed [Team webhook](interfaces.md#receive-a-local-webhook). Configure `KORA_TEAM_WEBHOOK_SECRETS` and `KORA_TEAM_REPAIR_LABEL` alongside `KORA_TEAM_REPAIR`. The [label record](../src/kora/standalone/local_repair.py) is a closed JSON object of at most 4 KiB. It pairs a binding and its Operator with one engineer, repository, issue and workflow attempt. Label admission requires a 40-character base SHA. An optional publisher must name the same numeric repository ID.

Without an `intake` setting, admission retains the original `checkout` and `tests/test_checkout.py` binding. To admit a different product repair, add an `intake` object to `KORA_TEAM_REPAIR` with `kind` set to `product`, the label's `binding_id` and numeric `repository_id`, and the exact approved `repo`, `path` and `check_sha256`. The server checks these pins against the repair settings and signed label. The review form binds the resulting repair key through approval. This option requires a label and accepts no graph improvement request.

A separate [ingress adapter](../examples/ci-intake/github-label.md) verifies one GitHub delivery per process and sends only local parameters to the primary Team HTTPS listener on loopback. Run it outside the API and worker with its own read-only GitHub App. The server uses the existing webhook, admission, receipt and commit review paths. It needs neither a public listener nor GitHub credentials. Publication remains a separate opt-in.

### Publishing an approved repair

By default a repair ends at local review. To offer one draft PR, run a [separate trusted publisher](../examples/flaky-test/publisher/README.md) alongside the checker before starting Team. The server owns the review, authorization and durable scheduling. The publisher reads the dedicated bare copy, checks the approved bytes and owns the connection to the host. Neither the worker nor the graph selects the publisher.

Set `KORA_TEAM_REPAIR_PUBLISHER` only on the server, in addition to `KORA_TEAM_REPAIR` with a 40-character base SHA. The [settings reader](../src/kora/standalone/repair_publisher.py) accepts one JSON object of at most 16 KiB with exactly two keys.

- `socket` is the absolute path of the publisher's private Unix socket, distinct from `check_socket`.
- `target` contains exactly `mode` (`simulation` or `github`), `owner`, `repository`, `base_branch` and four positive integer IDs (`repository_id`, `app_id`, `installation_id`, `bot_account_id`). Match the publisher configuration exactly. Invalid settings refuse startup.

The simulator uses a loopback HTTPS fixture. Only the explicit GitHub mode uses a dedicated App. Keep the same processes and settings through [settlement](execution.md#publishing-after-review). Drain outstanding runs before changing either binding. Enabling publication cannot upgrade an existing local approval.

### Opting in to a Docker worker

The installed [`runtime.docker` provider](../src/kora/plugins/runtime/docker/) exposes its configuration schema through `kora plugins list --json --schema`. Discovery never opens the Engine socket. To start the [Docker worker](../src/kora/standalone/team_docker_worker.py), select `--runtime docker` (or `KORA_WORKER_RUNTIME=docker`) and pass `--docker-config /absolute/path/worker.json`. Without both, or when qualification fails, the worker exits with code 78 and `worker_runtime_unavailable` before registration. HTTPS settings, CA validation and the credential exclusions in [the worker contract](trust.md) still apply. Neither HTTP client follows redirects or uses environment proxies.

**Discovery describes only the [`runtime` object](../src/kora/plugins/runtime/docker/runtime.py).** A complete `worker.json` also requires the sibling [`installation`](../src/kora/models/first_agent.py). This example follows the [offline admission fixture](../tests/team_authorization/test_team_docker_admission.py) with synthetic IDs and image digest. It illustrates the file format. The bundled Compose worker uses the local runtime. To bind a Docker worker, supply `KORA_TEAM_DOCKER_CONFIG` on the server and the same identifiers and runtime on both sides. Set the top-level `attach_stdio` boolean to true for native sessions. It defaults to false for lifecycle-only workers.

```json
{
  "runtime": {
    "socket_path": "/run/docker.sock",
    "state_root": "/worker",
    "execution_domain_id": "domain-1",
    "worker_id": "team-worker",
    "incarnation_id": "inc-1",
    "lease_epoch": 1,
    "image": "offline/candidate@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "user": "65534:65534",
    "entrypoint": ["/candidate"],
    "pids_limit": 16,
    "memory_bytes": 67108864
  },
  "installation": {
    "execution_domain_id": "domain-1",
    "runtime": {
      "selection_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
      "selection_revision": 1,
      "implementation_version": "1"
    },
    "vcs": {
      "selection_id": "01ARZ3NDEKTSV4RRFFQ69G5FAW",
      "selection_revision": 1,
      "implementation_version": "1"
    },
    "harness": {
      "selection_id": "01ARZ3NDEKTSV4RRFFQ69G5FAX",
      "selection_revision": 1,
      "implementation_version": "0.179.0"
    }
  },
  "harness": "codex"
}
```

Get the worker identity and the Docker, Git and harness selection IDs, revisions and versions from the installation owner who configured the trusted [server binding](../src/kora/standalone/team_server.py). Plugin discovery cannot supply those IDs. Match both execution-domain fields and the worker settings. Docker requires an explicit `--incarnation-id` or `KORA_WORKER_INCARNATION_ID` matching `runtime.incarnation_id`. Use first lease epoch 1. The top-level `harness` defaults to `codex` (0.179.0). For Claude Code, select `claude` (2.1.302). For Pi, select `pi` (1.10.0). Match `KORA_TEAM_WORKER_HARNESS`, the worker file and the installed provider version. The graph must use the same harness.

Replace the fixture paths, image and limits with the qualified host settings. Run as a process-group leader on the Linux host with an absolute Engine API 1.45 Unix socket, private local state directory, preloaded digest-pinned image whose Engine ID equals the configured digest, absolute candidate entrypoint, numeric non-root user and bounded memory and PID limits. The worker checks the host cgroup v2 mount at `/sys/fs/cgroup`, the memory and PID controllers and the Engine's cgroup driver before it polls. Selecting a harness grants no network access.

Only the first execute grant for a tool-free team agent can launch. The worker verifies grant history and seals the canonical Docker request over HTTPS. Both ends limit the request to half of `max_response_bytes`. With `attach_stdio=false` the worker uses the original lifecycle protocol with a base64 request in ordered `KORA_REQUEST_000`, `KORA_REQUEST_001` and subsequent environment entries. It cannot turn an exit status into an answer.

The [Docker team check](verification.md#docker-team-execution-on-linux) passes a separate operator copy of `DockerWorkerConfiguration` to `TeamWorkerBindingSettings.docker` and opens the worker with `attach_stdio=True`. The server validates identifiers, provider selections, versions and the image digest without opening the Engine socket. The worker and server independently prepare the same request. The worker attaches before start with no prompt or request in the environment. After startup it checks the active grant again and verifies the candidate before sending the rendered input. [Host adapters](../src/kora/plugins/runtime/docker/session.py) project native Claude Code, Codex or Pi events into an answer and usage. The test image includes a single-use loopback Messages or Responses fixture. The server reads its own bounded copy of this file and never requires the Engine socket.

The worker locks the first grant during submission. An identical grant may retry only while the registry has no reservation for the attempt. Ambiguous creation retains the original grant and binding for reconciliation. Immediately before sending a start request, the worker rechecks cancellation and the execution cutoff. If interrupted before start, it verifies container and volume identity, pristine creation state and absent cgroups before requesting non-forced removal. The grant and creation record remain to prevent relaunch. This path produces no termination or dispatcher acknowledgement and returns no capacity.

For a running candidate, the [original deadline](execution.md#attempts) fixes interruption and escalation 30 seconds apart. During shutdown, each identity or termination inspection can retry once on a timeout or transport error. Retrying confirmation never repeats a successful stop. Before either of at most two stop requests, the worker verifies the original container and binding and calculates the remaining grace. Cleanup requires durable termination evidence. An unresolved stop keeps capacity charged.

The supervisor checks the populated cgroup and requires [container termination](execution.md#docker-worker-closure-contract) before releasing either resource. It records the dispatcher acknowledgement before reporting closure. The server validates the sealed request, image, session and usage at publication. A teammate can then read the checked result. A replacement worker in the same execution domain can verify and retire the original candidate. It never launches a second session for the attempt. If capacity remains charged, follow the [recovery guidance](execution.md#when-docker-capacity-remains-charged).

Keep candidate and publisher in separate containers. The candidate must have no control mounts, Docker socket, privileged mode or host PID namespace. Verify whole-container termination and private sealed transfer before giving the publisher only its reviewed input and trusted metadata. This requires separate runtime conformance, including descendant, volume and secret isolation checks.

## Stack

ADR-0013 defines the stack. Use [pyproject.toml](../pyproject.toml), [uv.lock](../uv.lock), [web/package.json](../web/package.json) and [pnpm-lock.yaml](../web/pnpm-lock.yaml) for the exact versions and enabled extras.

| Area | Choice | Reason |
| --- | --- | --- |
| Control plane | Python 3.11+, asyncio, FastAPI, Starlette, Pydantic | Share validated types between operations while keeping I/O explicit |
| Persistence | SQLAlchemy async, Alembic, SQLite and PostgreSQL | Run locally and on a shared service with the same transition rules |
| Client surfaces | HTTPX, Typer, optional MCP SDK, OpenAPI-derived TypeScript client | Share the operations and error contract |
| Expressions and documents | CEL checking and evaluation, JSON Schema, versioned IR | Decide branches on data and validate outputs without executing graph-author code on the server |
| Observability | Structured logging and OpenTelemetry APIs | Correlate work by identity while keeping retained content out of diagnostics |
| Console | Strict TypeScript, React, Vite, CSS and Playwright | Inspect live and historical work with browser-level checks |
| Toolchain | uv, pnpm, Ruff, Pyright, ESLint, pytest | Reproduce the reviewed dependency graph and enforce strict checks |

The installed serving profile (ADR-0029) keeps Uvicorn and CEL support in the optional `serve` extra. Kora owns startup, the ASGI lifespan and shutdown. The ordinary local profile uses a foreground loopback server and checks the prepared schema before accepting requests. A local server configuration does not establish the readiness of an externally reachable team installation.

## Provider choices

Claude Code, Codex and Pi are the three required MVP harnesses. ADR-0004 and ADR-0005 separate vendor behavior from scheduling. Each integration exposes its supported operations and configuration through a [protocol](../src/kora/protocols/). Validate selected capabilities before granting work. Exercise real providers and protocol fakes against the same [conformance contracts](../src/kora/conformance/). Keep provider code and optional dependencies out of clients that only inspect declarations.

For `kora plugins list`, the [discovery child](../src/kora/cli/plugin_child.py) reads installed entry points and returns metadata. The built-in providers can describe their schemas without importing the Pi bridge, the GitHub HTTP transport or the VCS URL validator. Those modules load when executing the bridge, configuring GitHub change requests or validating a VCS reference. The parent checks every schema and diagnostic before accepting the listing.

- **Claude Code** uses the operator’s installed CLI for [personal execution](../src/kora/plugins/harness/claude/personal.py). Personal execution uses the operator's Claude login. The [local Team worker](interfaces.md#team-server-and-decoupled-worker) pins version 2.1.302 under a fresh profile with a dedicated Anthropic key. Both use the same scratch directory or Git worktree contract as Codex and Pi. The [stream reader](../src/kora/plugins/harness/claude/personal_stream.py) checks the selected model, session, tools, usage and structured result. The separate optional Claude Agent SDK adapter (ADR-0028) retains its own version pins, policy bridge and local Git publication path. Kora's HTTP client remains independent of the vendor client.
- **Codex** has a dedicated [app-server adapter](../src/kora/plugins/harness/codex/). The [personal service](verification.md#run-the-feedback-graph-on-a-mac) explicitly selects the operator's ChatGPT sign-in for each [personal session](../src/kora/plugins/harness/codex/personal.py) in a private scratch directory or assigned Git worktree. Codex owns authentication. Personal execution and API-key sessions have separate launch settings and billing classes. The [team profile](trust.md#installed-team-execution) binds a worker to a graph account and can exercise the installed app-server with offline replies. Real team provider access remains closed.
- **Pi** has two separate integrations. The [personal CLI adapter](../src/kora/plugins/harness/pi/personal.py) runs the user’s Pi executable. Personal runs use the operator's Pi defaults or the model selected on the node. Personal runs reject the reserved `kora-team` provider. The provider, API and requested model must stay consistent within each assistant message. A final `responseModel` updates usage attribution even when token counts stay unchanged. The [personal stream reader](../src/kora/plugins/harness/pi/personal_stream.py) checks tool calls, results and cumulative usage across multiple model responses. The [isolated team worker](../src/kora/plugins/runtime/local/team_pi.py) accepts only a local Responses peer and a disposable credential. The [team stream reader](../src/kora/plugins/harness/pi/personal_stream.py) checks the selected provider, API, model, message sequence, usage and termination before a structured result can enter the normal artifact path.
- The **Pi local runner** uses a pinned [Node.js SDK bridge](../src/kora/plugins/harness/pi/bridge/) in a candidate process (ADR-0030). The bridge, runtime, dependency closure and selected model profile must qualify together. The [ordinary local supervisor](../src/kora/plugins/runtime/local/installed_pi.py) binds the sealed session to the prepared checkout, private placements and verified kit. Only the original live SDK child receives the selected file credential after readiness. Each Read, Edit, Write and Bash action needs its own Policy decision. The SDK bridge has no first-grant Worker or Git publication route. See [installed Pi verification](verification.md#pi-in-the-installed-local-runner).
- Git, artifact storage, artifact types, policy, secrets and authentication have their own contracts. Preserve the boundaries for approvals, sensors and exporters even where implementation is pending. Check the [allowed imports](../tests/architecture/test_import_layers.py) before adding a dependency.

## Import boundaries

ADR-0026 keeps clients and execution packages independent of server internals. The [import test](../tests/architecture/test_import_layers.py) owns the direct import rules in `LAYERS` and checks the following invariants. Packages outside a declared layer or composition root are rejected. A new dependency must satisfy the direct edges and their transitive closure.

- The **server-free set** is `kora`, `graph`, `harness`, `policy`, `eval`, `extensions`, `errors`, `observability`, `cel`, `ir`, `protocols`, `models`, `client`, `executor`, `runner`, `worker`, `cli`, `mcp`, `mcp.stdio`, `plugins.runtime`, `plugins.harness`, `plugins.vcs`, `plugins.publisher`, `plugins.policy` and `plugins.secrets`.
- The **server set** is `db`, `engine`, `api`, `scheduler`, `cel_eval`, `plugins.authentication` and `plugins.approval`.

**Composition roots.** `kora.__main__`, `kora.standalone`, `kora.testing` and `kora.conformance` may import anything. No package imports a root.

The [SDK root](../src/kora/__init__.py) loads `Graph` and `compile_graph` from `kora.graph` and the asynchronous `Client` (also named `KoraClient`) from `kora.client` on demand. The graph compiler uses `ir`, `harness` and `policy`. Both `harness` and `policy` depend only on `ir` within Kora. The `eval` and `extensions` packages expose contracts from `protocols`. The `errors` package collects exceptions from `ir`, `client` and `graph` under `KoraError`.

Among the declared layers, only the SDK root, `errors`, `cli` and `mcp.stdio` may reach the graph compiler. Keep compiler imports out of control-plane code. Production modules cannot select testing fakes through incidental imports. Test composition and conformance roots opt into them explicitly.
